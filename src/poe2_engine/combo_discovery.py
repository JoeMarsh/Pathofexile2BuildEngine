"""Patch-agnostic Fast Black-Box Combo Discovery Engine for Path of Exile 2.

Discovers emergent multi-piece interactions (Unique + Keystone, Unique + Unique,
Unique + Ascendancy, Unique + Lineage/Core Support, and Attribute/Mana Stat-Stackers)
by treating Headless PoB2 as a fast black-box function `f(pieces) -> (DPS, EHP)`
and measuring true superadditivity:

    Synergy = (D_AB * D_0) / (D_A * D_B)

and multiplicative stat-stacker lift:

    StackLift = (D(piece, +stat) / D(piece, base)) / max(1.0, D(base, +stat) / D(base, base))

Verified blueprints are persisted to `data/cache/discovered_combos.json` for
automatic injection into MAP-Elites search.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections import defaultdict
try:
    from concurrent.futures import ProcessPoolExecutor, as_completed
except Exception:  # pragma: no cover - Pyodide / Emscripten has no _multiprocessing
    ProcessPoolExecutor = None  # type: ignore[assignment,misc]
    as_completed = None  # type: ignore[assignment]
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import networkx as nx

from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG, BudgetTier
from poe2_engine.data_extractor import GameData, GemInfo
from poe2_engine.economy import (
    EconomySnapshot,
    is_lineage_allowed_for_tier,
    price_of_lineage_support,
)
from poe2_engine import energy_trigger
from poe2_engine.game_combo_edges import (
    DbInput,
    MechanicEdge,
    extract_all_mechanic_edges,
    resolve_edge_tier,
)
from poe2_engine.gear import GearPlan, synthesize_gear_plan
from poe2_engine.optimizer import (
    DEFAULT_SKILL_SEEDS,
    _is_meta_totem,
    _is_meta_trigger,
    is_viable_main_skill,
)
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.uniques import (
    _active_unique_text,
    _slot_compatible,
    format_unique_for_pob,
)

DISCOVERED_COMBOS_FILENAME = "discovered_combos.json"
DISCOVERED_COMBOS_EXPERIMENTAL_FILENAME = "discovered_combos_experimental.json"

VALID_STAT_AXES: tuple[str, ...] = ("", "str_stack", "dex_stack", "int_stack", "mana_stack")

_STAT_AXIS_SYNTHETIC_MODS: dict[str, tuple[str, str]] = {
    "str_stack": ("+500 to Strength", "STR Stack"),
    "dex_stack": ("+500 to Dexterity", "DEX Stack"),
    "int_stack": ("+500 to Intelligence", "INT Stack"),
    "mana_stack": ("+2500 to maximum Mana", "Mana Stack"),
}

_SEED_SKILL_NAMES_LOW: frozenset[str] = frozenset(
    name.lower() for names in DEFAULT_SKILL_SEEDS.values() for name in names
)


# ---------------------------------------------------------------------------
# Blueprint Dataclass & JSON Persistence
# ---------------------------------------------------------------------------


@dataclass
class ComboBlueprint:
    """Verified emergent multi-piece or stat-stacker PoE2 build blueprint."""

    id: str
    label: str
    ascendancy_name: str
    main_skill: str
    locked_uniques: list[str] = field(default_factory=list)
    locked_keystones: list[str] = field(default_factory=list)
    locked_supports: list[str] = field(default_factory=list)
    stat_axis: str = ""
    offense_profile: str = ""
    defense_profile: str = ""
    empty_offhand: bool = False
    giants_blood_shield: bool = False
    synergy_ratio: float = 1.0
    dps_lift: float = 1.0
    ehp_lift: float = 1.0
    baseline_dps: float = 0.0
    combo_dps: float = 0.0
    summary: str = ""
    pieces: list[str] = field(default_factory=list)
    discovered_at: float = field(default_factory=time.time)
    trigger_host: str = ""
    trigger_payload: str = ""
    required_ascendancy_notable: str = ""
    rule_ids: list[str] = field(default_factory=list)
    rule_tier: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "ascendancy_name": self.ascendancy_name,
            "main_skill": self.main_skill,
            "locked_uniques": list(self.locked_uniques),
            "locked_keystones": list(self.locked_keystones),
            "locked_supports": list(self.locked_supports),
            "stat_axis": self.stat_axis,
            "offense_profile": self.offense_profile,
            "defense_profile": self.defense_profile,
            "empty_offhand": bool(self.empty_offhand),
            "giants_blood_shield": bool(self.giants_blood_shield),
            "synergy_ratio": round(float(self.synergy_ratio), 4),
            "dps_lift": round(float(self.dps_lift), 4),
            "ehp_lift": round(float(self.ehp_lift), 4),
            "baseline_dps": round(float(self.baseline_dps), 2),
            "combo_dps": round(float(self.combo_dps), 2),
            "summary": self.summary,
            "pieces": list(self.pieces),
            "discovered_at": float(self.discovered_at),
            "trigger_host": self.trigger_host,
            "trigger_payload": self.trigger_payload,
            "required_ascendancy_notable": self.required_ascendancy_notable,
            "rule_ids": list(self.rule_ids),
            "rule_tier": int(self.rule_tier),
        }

    def to_badge_dict(self) -> dict[str, Any]:
        """Compact UI/archive metadata payload for `ArchiveEntry.discovered_combo`."""
        return {
            "id": self.id,
            "label": self.label,
            "pieces": list(self.pieces),
            "synergy_ratio": round(float(self.synergy_ratio), 3),
            "dps_lift": round(float(self.dps_lift), 3),
            "ehp_lift": round(float(self.ehp_lift), 3),
            "stat_axis": self.stat_axis,
            "summary": self.summary,
            "trigger_host": self.trigger_host,
            "trigger_payload": self.trigger_payload,
            "required_ascendancy_notable": self.required_ascendancy_notable,
            "rule_ids": list(self.rule_ids),
            "rule_tier": int(self.rule_tier),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ComboBlueprint":
        stat_axis = str(data.get("stat_axis", "") or "").strip().lower()
        if stat_axis not in VALID_STAT_AXES:
            stat_axis = ""
        raw_tier = data.get("rule_tier", 1)
        try:
            rule_tier = int(raw_tier) if raw_tier is not None else 1
        except (TypeError, ValueError):
            rule_tier = 1
        return cls(
            id=str(data.get("id", "")),
            label=str(data.get("label", "")),
            ascendancy_name=str(data.get("ascendancy_name", "")),
            main_skill=str(data.get("main_skill", "")),
            locked_uniques=[str(x) for x in (data.get("locked_uniques") or []) if str(x).strip()],
            locked_keystones=[str(x) for x in (data.get("locked_keystones") or []) if str(x).strip()],
            locked_supports=[str(x) for x in (data.get("locked_supports") or []) if str(x).strip()],
            stat_axis=stat_axis,
            offense_profile=str(data.get("offense_profile", "") or ""),
            defense_profile=str(data.get("defense_profile", "") or ""),
            empty_offhand=bool(data.get("empty_offhand", False)),
            giants_blood_shield=bool(data.get("giants_blood_shield", False)),
            synergy_ratio=float(data.get("synergy_ratio", 1.0) or 1.0),
            dps_lift=float(data.get("dps_lift", 1.0) or 1.0),
            ehp_lift=float(data.get("ehp_lift", 1.0) or 1.0),
            baseline_dps=float(data.get("baseline_dps", 0.0) or 0.0),
            combo_dps=float(data.get("combo_dps", 0.0) or 0.0),
            summary=str(data.get("summary", "") or ""),
            pieces=[str(x) for x in (data.get("pieces") or []) if str(x).strip()],
            discovered_at=float(data.get("discovered_at", time.time()) or time.time()),
            trigger_host=str(data.get("trigger_host", "") or ""),
            trigger_payload=str(data.get("trigger_payload", "") or ""),
            required_ascendancy_notable=str(data.get("required_ascendancy_notable", "") or ""),
            rule_ids=[str(x) for x in (data.get("rule_ids") or []) if str(x).strip()],
            rule_tier=rule_tier,
        )


def _make_combo_id(ascendancy_name: str, main_skill: str, parts: list[str]) -> str:
    raw = "_".join([ascendancy_name, main_skill, *parts])
    slug = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")
    base = f"combo_{slug}"
    if len(base) <= 92:
        return base
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return f"{base[:83]}_{digest}"


SCREENER_VERSION = "1.0.0-honest"


def save_discovered_combos(
    blueprints: list[ComboBlueprint],
    cache_dir: Path = CACHE_DIR,
    tree_version: str = "",
) -> Path:
    """Atomically persist ONLY official (`rule_tier == 1`) `ComboBlueprint`s to `cache_dir/discovered_combos.json`."""
    official_bps = [bp for bp in blueprints if int(bp.rule_tier) == 1]
    target_dir = Path(cache_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / DISCOVERED_COMBOS_FILENAME
    payload = {
        "version": 2,
        "tree_version": str(tree_version or ""),
        "screener_version": SCREENER_VERSION,
        "generated_at": time.time(),
        "count": len(official_bps),
        "combos": [bp.to_dict() for bp in official_bps],
    }
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp_path.replace(path)
    return path


def save_experimental_combos(
    blueprints: list[ComboBlueprint],
    cache_dir: Path = CACHE_DIR,
    tree_version: str = "",
) -> Path:
    """Atomically persist ONLY Tier-2 experimental `ComboBlueprint`s separately (never Tier 3, never official)."""
    exp_bps = [bp for bp in blueprints if int(bp.rule_tier) == 2]
    target_dir = Path(cache_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / DISCOVERED_COMBOS_EXPERIMENTAL_FILENAME
    payload = {
        "version": 2,
        "experimental": True,
        "tree_version": str(tree_version or ""),
        "screener_version": SCREENER_VERSION,
        "generated_at": time.time(),
        "count": len(exp_bps),
        "combos": [bp.to_dict() for bp in exp_bps],
    }
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp_path.replace(path)
    return path


def load_experimental_combos(cache_dir: Path = CACHE_DIR) -> list[ComboBlueprint]:
    """Load persisted Tier-2 experimental `ComboBlueprint`s from `cache_dir/discovered_combos_experimental.json`."""
    path = Path(cache_dir) / DISCOVERED_COMBOS_EXPERIMENTAL_FILENAME
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = raw.get("combos", raw) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    out: list[ComboBlueprint] = []
    for item in items:
        if isinstance(item, dict) and item.get("main_skill") and item.get("ascendancy_name"):
            try:
                bp = ComboBlueprint.from_dict(item)
                if int(bp.rule_tier) == 2:
                    out.append(bp)
            except Exception:
                continue
    return out


def load_discovered_combos_meta(cache_dir: Path = CACHE_DIR) -> dict[str, Any]:
    """Return version metadata from `discovered_combos.json` without failing on missing/corrupt files."""
    path = Path(cache_dir) / DISCOVERED_COMBOS_FILENAME
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def ensure_discovered_combos(
    game_data: GameData,
    economy: EconomySnapshot | None = None,
    cache_dir: Path = CACHE_DIR,
    auto_refresh: bool = False,
    workers: int = 12,
    max_probes: int = 1200,
) -> list[ComboBlueprint]:
    """Load cached combos in 0ms when `(tree_version, screener_version)` match; optionally auto-refresh on patch/version drift."""
    meta = load_discovered_combos_meta(cache_dir)
    cached_tree = str(meta.get("tree_version", "") or "")
    cached_ver = str(meta.get("screener_version", "") or "")
    is_fresh = bool(meta.get("combos")) and cached_tree == str(game_data.tree_version) and cached_ver == SCREENER_VERSION
    if is_fresh or not auto_refresh:
        return load_discovered_combos(cache_dir)
    return discover_combos(
        game_data=game_data,
        economy=economy,
        budget_name="endgame",
        workers=workers,
        max_probes=max_probes,
        cache_dir=cache_dir,
    )


def load_discovered_combos(cache_dir: Path = CACHE_DIR) -> list[ComboBlueprint]:
    """Load persisted official (`rule_tier == 1`) `ComboBlueprint`s from `cache_dir/discovered_combos.json`."""
    path = Path(cache_dir) / DISCOVERED_COMBOS_FILENAME
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = raw.get("combos", raw) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    out: list[ComboBlueprint] = []
    for item in items:
        if isinstance(item, dict) and item.get("main_skill") and item.get("ascendancy_name"):
            try:
                bp = ComboBlueprint.from_dict(item)
                if int(bp.rule_tier) == 1:
                    out.append(bp)
            except Exception:
                continue
    return out


# ---------------------------------------------------------------------------
# Stage 1 — Data-Driven Mod-Graph Mechanic Classification
# ---------------------------------------------------------------------------

# Strip negative/immunity clauses before tagging so "Immune to Chaos Damage and Bleeding"
# or "You cannot be chilled or frozen" never creates false offensive tags.
_IMMUNITY_STRIP_RE = re.compile(
    r"(?:immune to|cannot be|unaffected by|cannot inflict)\s+[^\n.;]+",
    re.IGNORECASE,
)

_MECHANIC_PATTERNS: dict[str, re.Pattern[str]] = {
    "str_stack": re.compile(r"per \d+\s+(?:total\s+)?strength|%\s+increased strength"),
    "dex_stack": re.compile(r"per \d+\s+(?:total\s+)?dexterity|%\s+increased dexterity"),
    "int_stack": re.compile(r"per \d+\s+(?:total\s+)?intelligence|%\s+increased intelligence"),
    "attr_stack": re.compile(
        r"per \d+\s+attributes|(?:\+\(\d+-\d+\)|\+\d+)\s+to all attributes|%\s+increased attributes|"
        r"inherent bonuses gained from attributes"
    ),
    "mana_stack": re.compile(
        r"per \d+\s+(?:maximum\s+)?mana|%\s+of\s+(?:your\s+)?maximum mana|of maximum mana|"
        r"damage is taken from mana|%\s+increased maximum mana|convert.*energy shield to maximum mana|"
        r"gains?.*extra.*damage.*per \d+.*mana"
    ),
    "low_life": re.compile(r"low life|reserve[sd]?\s+\d+%.*life|while at \d+% of maximum life"),
    "ci": re.compile(r"chaos inoculation|maximum life (?:is|becomes) 1"),
    "life_cost": re.compile(
        r"spells which cost life|cost(?:s)?\s+(?:an additional\s+)?life|mana costs? converted to life|"
        r"base life cost|life cost|life instead of mana"
    ),
    "ele_convert": re.compile(
        r"elemental damage.*(?:bleed|poison|chaos)|converted to (?:fire|cold|lightning|chaos)|"
        r"damage as extra (?:fire|cold|lightning|chaos)|all damage.*contributes to|non-chaos"
    ),
    "ailment_scale": re.compile(
        r"per .*ailment|each (?:type of )?(?:elemental )?ailment|per \d+% chill magnitude|"
        r"ignite magnitude|shock magnitude|bleeding.*magnitude|poison.*magnitude|aggravated"
    ),
    "spell_to_attack": re.compile(r"spell damage also apply to attack"),
    "empty_offhand": re.compile(
        r"off[- ]hand is empty|empty off[- ]hand|both of your hand slots are empty|while unarmed|unarmed attacks"
    ),
    "shield_scale": re.compile(
        r"from equipped shield|on equipped shield|wield two-handed.*in one hand|equipped shield"
    ),
    "block_scale": re.compile(r"when you block|block chance|damage taken.*block"),
    "minion_scale": re.compile(
        r"minion|allies in your presence|spirit reservation|equipped amulet apply to your minions"
    ),
    "charge_scale": re.compile(
        r"per (?:power|frenzy|endurance) charge|maximum (?:power|frenzy|endurance) charges|"
        r"gain (?:a|an additional) (?:power|frenzy|endurance) charge|instead of (?:frenzy|power|endurance) charges|"
        r"consum(?:e|ing) a? ?(?:power|frenzy|endurance) charge"
    ),
    "crit_scale": re.compile(
        r"critical (?:hit|strike) chance|critical damage bonus|critical hits ignore|bifurcate|inevitable critical"
    ),
    "es_scale": re.compile(
        r"maximum energy shield|energy shield on equipped|energy shield recharge|convert.*energy shield|item energy shield"
    ),
    "evasion_scale": re.compile(
        r"item evasion|evasion rating on equipped|evasion.*armour|evasion.*elemental"
    ),
    "bleed_scale": re.compile(r"bleed|bleeding|more maximum physical attack"),
    "poison_scale": re.compile(r"poison|contributes to poison"),
    "chaos_scale": re.compile(r"chaos damage|wither|unholy might"),
    "fire_scale": re.compile(r"fire damage|ignite|flammability"),
    "cold_scale": re.compile(r"cold damage|chill magnitude|freeze"),
    "lightning_scale": re.compile(r"lightning damage|chance to shock|electrocute"),
    "quiver_scale": re.compile(r"equipped quiver"),
    "ring_scale": re.compile(r"equipped ring|reflects your other ring"),
    "rage_scale": re.compile(r"maximum rage|per \d+ rage|rage spent|every \d+ rage"),
    "totem_scale": re.compile(r"totem limit|summoned totems"),
    "spell_dmg_scale": re.compile(r"increased spell damage|spell damage per"),
}

# Strict stat-stacker trigger patterns (scales WITH the target stat)
_STAT_STACK_PATTERNS: dict[str, re.Pattern[str]] = {
    "str_stack": re.compile(r"per \d+\s+(?:total\s+)?strength|%\s+increased strength"),
    "dex_stack": re.compile(r"per \d+\s+(?:total\s+)?dexterity|%\s+increased dexterity"),
    "int_stack": re.compile(r"per \d+\s+(?:total\s+)?intelligence|%\s+increased intelligence"),
    "mana_stack": re.compile(
        r"per \d+\s+(?:maximum\s+)?mana|%\s+of\s+(?:your\s+)?maximum mana|of maximum mana|"
        r"damage is taken from mana|%\s+increased maximum mana"
    ),
}

# High-precision directed mechanic bridges (only genuine mechanical interactions!)
_CORE_MECHANIC_TAGS: frozenset[str] = frozenset({
    "str_stack", "dex_stack", "int_stack", "attr_stack", "mana_stack",
    "low_life", "ci", "life_cost", "ele_convert", "ailment_scale",
    "spell_to_attack", "empty_offhand", "shield_scale", "block_scale",
    "minion_scale", "charge_scale", "bleed_scale", "poison_scale",
    "quiver_scale", "ring_scale", "rage_scale", "totem_scale",
})

_MECHANIC_BRIDGES: dict[str, frozenset[str]] = {
    "str_stack": frozenset({"str_stack", "attr_stack", "int_stack", "dex_stack"}),
    "dex_stack": frozenset({"dex_stack", "attr_stack", "int_stack", "str_stack"}),
    "int_stack": frozenset({"int_stack", "attr_stack", "dex_stack", "str_stack", "mana_stack"}),
    "attr_stack": frozenset({"str_stack", "dex_stack", "int_stack", "attr_stack"}),
    "mana_stack": frozenset({"mana_stack", "es_scale", "int_stack"}),
    "low_life": frozenset({"low_life", "crit_scale"}),
    "ci": frozenset({"ci", "es_scale"}),
    "life_cost": frozenset({"life_cost"}),
    "ele_convert": frozenset({"ele_convert", "ailment_scale", "poison_scale", "bleed_scale", "chaos_scale"}),
    "ailment_scale": frozenset({"ele_convert", "ailment_scale", "cold_scale", "fire_scale", "lightning_scale", "bleed_scale", "poison_scale"}),
    "spell_to_attack": frozenset({"spell_dmg_scale", "mana_stack", "es_scale"}),
    "empty_offhand": frozenset({"empty_offhand", "evasion_scale", "es_scale"}),
    "shield_scale": frozenset({"shield_scale", "block_scale"}),
    "block_scale": frozenset({"shield_scale", "block_scale"}),
    "minion_scale": frozenset({"minion_scale"}),
    "charge_scale": frozenset({"charge_scale", "crit_scale"}),
    "bleed_scale": frozenset({"bleed_scale"}),
    "poison_scale": frozenset({"poison_scale", "ele_convert", "chaos_scale"}),
    "quiver_scale": frozenset({"quiver_scale", "ele_convert", "cold_scale", "fire_scale", "lightning_scale"}),
    "ring_scale": frozenset({"ring_scale", "ailment_scale", "chaos_scale", "mana_stack", "minion_scale"}),
    "rage_scale": frozenset({"rage_scale"}),
    "totem_scale": frozenset({"totem_scale"}),
    "spell_dmg_scale": frozenset({"spell_to_attack"}),
}

_EXCLUDED_UNIQUE_CATEGORIES: frozenset[str] = frozenset({"flask", "charm", "jewel"})


def classify_mechanic_tags(text: str) -> set[str]:
    """Extract patch-agnostic mechanic tags purely from normalized PoE2 mod text."""
    raw_low = (text or "").lower()
    if not raw_low:
        return set()
    cleaned = _IMMUNITY_STRIP_RE.sub("", raw_low)
    tags: set[str] = set()
    for tag, pat in _MECHANIC_PATTERNS.items():
        if pat.search(cleaned):
            tags.add(tag)
    return tags


def detect_stat_axes(text: str) -> list[str]:
    """Return stat-stacker axes (`str_stack`/`dex_stack`/`int_stack`/`mana_stack`) explicitly scaled by `text`."""
    raw_low = (text or "").lower()
    if not raw_low:
        return []
    cleaned = _IMMUNITY_STRIP_RE.sub("", raw_low)
    axes: list[str] = []
    for axis, pat in _STAT_STACK_PATTERNS.items():
        if pat.search(cleaned):
            axes.append(axis)
    return axes


def _tags_bridge(tags_a: set[str], tags_b: set[str]) -> set[str]:
    """Return high-signal mechanic tags bridging piece A and piece B."""
    bridged: set[str] = set()
    for ta in tags_a:
        targets = _MECHANIC_BRIDGES.get(ta)
        if targets:
            hits = targets & tags_b
            if hits:
                bridged.add(ta)
                bridged.update(hits)
    for tb in tags_b:
        targets = _MECHANIC_BRIDGES.get(tb)
        if targets:
            hits = targets & tags_a
            if hits:
                bridged.add(tb)
                bridged.update(hits)
    return bridged


def _two_hand_and_one_hand_mace_bases(game_data: GameData) -> tuple[set[str], set[str]]:
    two_h: set[str] = set()
    one_h: set[str] = set()
    for b in game_data.bases_by_type.get("Two Hand Mace", []):
        nm = str(b.get("name", "")).strip().lower()
        if nm:
            two_h.add(nm)
    for b in game_data.bases_by_type.get("One Hand Mace", []):
        nm = str(b.get("name", "")).strip().lower()
        if nm:
            one_h.add(nm)
    return two_h, one_h


def _skill_weapon_families(gem: GemInfo) -> list[str]:
    """Return concrete PoE2 weapon types legal for `gem` (100% data-driven from `GemInfo`)."""
    tags = set(gem.tags)
    if gem.weapon_types:
        out: list[str] = []
        for wt in gem.weapon_types:
            # PoB2 labels Quarterstaff attack gems as weapon_types=["Staff"], whereas gear.py distinguishes "Quarterstaff" vs caster "Staff"
            if wt == "Staff" and "attack" in tags and "spell" not in tags:
                out.append("Quarterstaff")
            else:
                out.append(wt)
        return out
    if "minion" in tags:
        return ["Sceptre"]
    if "spell" in tags:
        return ["Wand", "Staff"]
    if "bow" in tags:
        return ["Bow"]
    if "crossbow" in tags:
        return ["Crossbow"]
    if "spear" in tags:
        return ["Spear"]
    if "quarterstaff" in tags:
        return ["Quarterstaff"]
    if "talisman" in tags or "shapeshift" in tags:
        return ["Talisman"]
    if "slam" in tags or "strike" in tags or "melee" in tags:
        return ["Two Hand Mace", "One Hand Mace"]
    if "attack" in tags and "spell" not in tags:
        return ["Dagger"]
    return ["Wand"]


def _skill_mechanic_tags(gem: GemInfo) -> set[str]:
    """Infer mechanic tags of an active skill from its PoB2 tags and description."""
    tags = set(gem.tags)
    out: set[str] = set()
    if "minion" in tags:
        out.add("minion_scale")
    if "totem" in tags:
        out.add("totem_scale")
    if "fire" in tags:
        out.add("fire_scale")
    if "cold" in tags:
        out.add("cold_scale")
    if "lightning" in tags:
        out.add("lightning_scale")
    if "chaos" in tags:
        out.add("chaos_scale")
    if "bleed" in tags or "physical" in tags:
        out.add("bleed_scale")
    if "poison" in tags:
        out.add("poison_scale")
    if "attack" in tags:
        out.add("attack")
    if "spell" in tags:
        out.add("spell")
    out.update(classify_mechanic_tags(gem.description or ""))
    return out


def _select_representative_skills(game_data: GameData) -> list[GemInfo]:
    """Pick a diverse, patch-agnostic set of direct-damage main skills spanning every weapon & archetype."""
    viable = [
        g for g in game_data.active_gems
        if is_viable_main_skill(g)
        and not _is_meta_trigger(g)
        and not _is_meta_totem(g)
    ]
    buckets: dict[tuple[str, str, str], list[GemInfo]] = defaultdict(list)
    for g in viable:
        tags = set(g.tags)
        desc_low = (g.description or "").lower()
        # Skip pure corpse-detonation or cloud-only skills that ignore weapon/spell flat scaling
        if any(
            p in desc_low
            for p in (
                "detonate a corpse",
                "explodes corpses",
                "poisonous cloud",
                "toxic cloud",
                "gas cloud",
            )
        ):
            continue
        if any(
            w in g.name.lower()
            for w in (
                "detonate dead",
                "gas arrow",
                "gas grenade",
                "forge hammer",
                "eye of winter",
                "entangle",
                "molten blast",
                "dark effigy",
                "hexblast",
                "elemental sundering",
                "flicker strike",
                "falling thunder",
                "stampede",
            )
        ):
            continue
        if tags & {"plant", "orb", "hazard", "nova"}:
            continue
        wtypes = _skill_weapon_families(g)
        primary_w = wtypes[0] if wtypes else "Wand"
        if "minion" in tags:
            kind = "minion"
            elem = "cold" if "cold" in tags else ("fire" if "fire" in tags else ("lightning" if "lightning" in tags else "phys"))
        elif "totem" in tags:
            kind = "totem"
            elem = "chaos" if "chaos" in tags else ("fire" if "fire" in tags else "phys")
        elif "spell" in tags:
            kind = "spell"
            elem = (
                "lightning" if "lightning" in tags
                else ("cold" if "cold" in tags else ("fire" if "fire" in tags else ("chaos" if "chaos" in tags else "phys")))
            )
        else:
            kind = "attack"
            elem = (
                "poison" if ("poison" in tags or "poison" in desc_low)
                else ("bleed" if ("bleed" in tags or "bleed" in desc_low)
                else ("lightning" if "lightning" in tags
                else ("cold" if "cold" in tags
                else ("fire" if "fire" in tags
                else ("chaos" if "chaos" in tags else "phys")))))
            )
        buckets[(kind, primary_w, elem)].append(g)

    selected: list[GemInfo] = []
    seen_names: set[str] = set()
    for key in sorted(buckets.keys()):
        cands = buckets[key]
        cands.sort(
            key=lambda g: (
                0 if g.name.lower() in _SEED_SKILL_NAMES_LOW else 1,
                0 if "channelling" not in g.tags else 1,
                0 if "grenade" not in g.tags else 1,
                0 if not g.has_second_effect else 1,
                -g.tier,
                g.name,
            )
        )
        take = 2 if key[0] in ("attack", "spell") else 1
        for g in cands[:take]:
            if g.name not in seen_names:
                seen_names.add(g.name)
                selected.append(g)
    return selected


def _index_ascendancies(game_data: GameData) -> list[dict[str, Any]]:
    """Index all ascendancies with their class, start node, notables, and data-driven mechanic tags."""
    out: list[dict[str, Any]] = []
    for cls in sorted(game_data.classes.values(), key=lambda c: c.id):
        for asc in cls.ascendancies:
            notables: list[dict[str, Any]] = []
            asc_tags: set[str] = set()
            asc_graph = game_data.ascendancy_graphs.get(asc.name)
            asc_paths: dict[int, list[int]] = {}
            if asc_graph is not None and asc.start_node_id is not None and asc.start_node_id in asc_graph:
                asc_paths = {
                    int(k): list(v)
                    for k, v in nx.single_source_shortest_path(asc_graph, asc.start_node_id).items()
                }
            for nid, nd in game_data.nodes.items():
                if nd.get("ascendancyName") == asc.name and nd.get("isNotable"):
                    st_text = "\n".join(str(s) for s in (nd.get("stats") or []))
                    ntags = classify_mechanic_tags(st_text)
                    naxes = detect_stat_axes(st_text)
                    asc_tags.update(ntags)
                    path = asc_paths.get(int(nid), [])
                    if path:
                        notables.append({
                            "id": int(nid),
                            "name": str(nd.get("name", "")),
                            "stats_text": st_text,
                            "tags": ntags,
                            "stat_axes": naxes,
                            "path": path,
                        })
            out.append({
                "class_info": cls,
                "asc_info": asc,
                "name": asc.name,
                "class_name": cls.name,
                "tags": asc_tags,
                "notables": notables,
            })
    return out


def _index_keystones(game_data: GameData) -> list[dict[str, Any]]:
    """Index all passive tree keystones with their mechanic tags."""
    out: list[dict[str, Any]] = []
    for nid, nd in sorted(game_data.nodes.items()):
        if not nd.get("isKeystone"):
            continue
        name = str(nd.get("name", "")).strip()
        if not name:
            continue
        st_text = "\n".join(str(s) for s in (nd.get("stats") or []))
        tags = classify_mechanic_tags(f"{name}\n{st_text}")
        out.append({
            "id": int(nid),
            "name": name,
            "stats_text": st_text,
            "tags": tags,
        })
    return out


def _index_budget_uniques(
    game_data: GameData,
    economy: EconomySnapshot,
    tier: BudgetTier,
) -> list[dict[str, Any]]:
    """Classify all budget-legal PoE2 uniques purely from their active mod text."""
    if tier.is_ssf or not tier.allow_uniques or tier.max_divines <= 0.0:
        return []
    max_u_price = min(tier.max_divines, tier.max_unique_divines)
    valid_base_names = {str(b.get("name", "")).strip().lower() for b in game_data.bases if b.get("name")}
    out: list[dict[str, Any]] = []
    for u in game_data.uniques:
        cat = str(u.get("category", "")).strip().lower()
        if cat in _EXCLUDED_UNIQUE_CATEGORIES:
            continue
        name = str(u.get("name", "")).strip()
        base = str(u.get("base", "")).strip()
        raw = str(u.get("raw", ""))
        if not name or not raw:
            continue
        if base and valid_base_names and base.lower() not in valid_base_names and "prism of belief" not in name.lower():
            continue
        if cat == "generated" and ("jewel" in base.lower() or "diamond" in base.lower()):
            continue
        price = economy.price_of_unique(name)
        if price > max_u_price:
            continue
        active_txt = _active_unique_text(raw)
        tags = classify_mechanic_tags(active_txt)
        axes = detect_stat_axes(active_txt)
        if not tags and not axes:
            continue
        out.append({
            "name": name,
            "base": base,
            "category": cat,
            "raw": raw,
            "active_text": active_txt,
            "price": float(price),
            "tags": tags,
            "stat_axes": axes,
        })
    return out


def _index_candidate_supports(
    game_data: GameData,
    economy: EconomySnapshot,
    tier: BudgetTier,
    *,
    include_experimental: bool = False,
) -> list[dict[str, Any]]:
    """Index budget-legal Lineage supports + mechanic-defining core supports/spirit gems.

    Skill-granting supports are strictly gated through `game_combo_edges.resolve_edge_tier`
    (`verified_interactions.json`) rather than hardcoded allowlists/blocklists.
    """
    allow_lineage = is_lineage_allowed_for_tier(tier.name, tier.character_level)
    out: list[dict[str, Any]] = []
    for g in game_data.support_gems:
        name_low = g.name.lower()
        g_tags = set(g.tags)
        desc = (g.description or "").lower()
        if g.tier == 0 and not g.is_lineage and name_low != "scouring flame":
            continue
        if "conditional" in g_tags:
            continue
        if desc.startswith("dnt") or any(
            bad_desc in desc
            for bad_desc in (
                "unable to deal or take damage",
                "cannot deal damage",
                "not on low life",
                "cannot be used",
                "glory requirement",
                "flask charge",
                "during the effect of your life flask",
                "gain a cooldown",
                "gain a long cooldown",
                "gain a moderate cooldown",
                "gaining a cooldown",
                "adding a cooldown",
                "cost runic ward",
                "cannot reload normally",
                "remove all rage",
                "corrupted blood on you",
                "sacrifice a portion of your life",
                "lose life, mana, and energy shield",
                "lose life based on your rage",
            )
        ):
            continue

        sup_rule_ids: list[str] = []
        sup_rule_tier = 1
        is_skill_granting = ("grants_active_skill" in g_tags) or bool(g.has_second_effect)
        if is_skill_granting:
            granted_label = str(g.stat_sets[0].get("label") or "").strip() if g.stat_sets else ""
            edge = MechanicEdge(
                kind="skill_granting_support",
                source_kind="support",
                source_name=g.name,
                bridge_name=granted_label,
                target_kind="support_host_type",
                target_name="",
            )
            sup_rule_tier, resolved_ids = resolve_edge_tier(edge)
            if sup_rule_tier == 3:
                continue
            if sup_rule_tier == 2 and not include_experimental:
                continue
            sup_rule_ids = list(resolved_ids)

        if g.is_lineage:
            if not allow_lineage:
                continue
            price = price_of_lineage_support(g.name, economy=economy)
            if price > tier.max_divines:
                continue
        elif not is_skill_granting:
            if not any(k in desc for k in ("cost life", "life instead of mana", "converted to", "per ailment", "damage as extra")):
                continue
        blob = f"{g.name}\n{g.description or ''}\n{' '.join(g.tags)}"
        tags = classify_mechanic_tags(blob)
        if not tags and not is_skill_granting:
            continue
        out.append({
            "gem": g,
            "name": g.name,
            "is_lineage": bool(g.is_lineage),
            "is_spirit_buff": False,
            "tags": tags,
            "stat_axes": detect_stat_axes(blob),
            "rule_ids": sup_rule_ids,
            "rule_tier": sup_rule_tier,
        })

    for sg in game_data.spirit_gems:
        if sg.is_support or sg.spirit_cost <= 0:
            continue
        sg_tags = set(sg.tags)
        if sg_tags & {"meta", "trigger", "minion", "curse", "mark"}:
            continue
        blob = f"{sg.name}\n{sg.description or ''}\n{' '.join(sg.tags)}"
        tags = classify_mechanic_tags(blob)
        axes = detect_stat_axes(blob)
        if "mana" in blob.lower() and ("spell" in blob.lower() or "lightning" in blob.lower()) and "extra" in blob.lower():
            tags.add("mana_stack")
            if "mana_stack" not in axes:
                axes.append("mana_stack")
        if tags or axes:
            out.append({
                "gem": sg,
                "name": sg.name,
                "is_lineage": False,
                "is_spirit_buff": True,
                "tags": tags,
                "stat_axes": axes,
                "rule_ids": [],
                "rule_tier": 1,
            })
    return out


def _compatible_skills_for_unique(
    u: dict[str, Any],
    skills: list[GemInfo],
    two_h_maces: set[str],
    one_h_maces: set[str],
    giants_blood_shield: bool = False,
    empty_offhand: bool = False,
    limit: int = 4,
) -> list[tuple[GemInfo, str, str]]:
    """Return `(skill, weapon_type, slot)` triples strictly compatible with unique `u`."""
    utags = u["tags"]
    utxt = u["active_text"]
    cat = u["category"]
    base = u["base"]
    raw = u["raw"]

    only_unarmed = "unarmed" in utxt and "quarterstaff" not in utxt
    if only_unarmed:
        # Pure unarmed uniques (e.g. Facebreaker) require Hollow Palm / unarmed attacks
        return []

    only_spell = (
        ("spell" in utxt or "cast speed" in utxt)
        and "attack" not in utxt
        and "spell_to_attack" not in utags
        and "minion_scale" not in utags
    )
    only_attack = (
        (
            "to attacks" in utxt
            or "attack damage" in utxt
            or "attack fire damage" in utxt
            or "attack cold damage" in utxt
            or "attack lightning damage" in utxt
            or "attacks have" in utxt
            or "weapon damage" in utxt
            or "with this weapon" in utxt
            or "for attacks" in utxt
            or "attack speed" in utxt
            or "spell_to_attack" in utags
        )
        and ("spell damage" not in utxt or "spell_to_attack" in utags)
    )
    only_minion = "minion_scale" in utags and not (utags & {"str_stack", "dex_stack", "int_stack", "mana_stack"})

    matches: list[tuple[float, str, GemInfo, str, str]] = []
    for sk in skills:
        stags = set(sk.tags)
        is_min = "minion" in stags
        is_sp = "spell" in stags
        is_atk = "attack" in stags
        if only_minion and not is_min:
            continue
        if only_spell and not is_sp:
            continue
        if only_attack and not is_atk:
            continue
        if is_min and "minion_scale" not in utags and cat != "amulet":
            continue

        w_candidates = _skill_weapon_families(sk)
        if giants_blood_shield:
            w_candidates = [w for w in w_candidates if w in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe")]
            if not w_candidates:
                continue

        for wt in w_candidates:
            if cat == "staff":
                is_qstaff_u = "quarterstaff" in base.lower() or "warstaff" in base.lower()
                wt_low = wt.lower()
                if is_qstaff_u:
                    if not (is_atk and ("staff" in wt_low or "quarterstaff" in wt_low)):
                        continue
                else:
                    if not (is_sp and "staff" in wt_low and "quarterstaff" not in wt_low):
                        continue
            slot = _slot_compatible(
                cat,
                wt,
                base=base,
                raw=raw,
                two_hand_mace_bases=two_h_maces,
                one_hand_mace_bases=one_h_maces,
                empty_offhand=empty_offhand,
                giants_blood_shield=giants_blood_shield,
            )
            if not slot:
                continue
            sk_mtags = _skill_mechanic_tags(sk)
            overlap = len(_tags_bridge(utags, sk_mtags)) + len(utags & sk_mtags)
            # Prefer direct hit/projectile/strike/slam skills over DoT/duration-only skills
            direct_bonus = 1.5 if (stags & {"projectile", "strike", "slam", "chaining"}) else 0.0
            dot_pen = -1.0 if ("duration" in stags and "attack" not in stags and "minion" not in stags and not (stags & {"projectile", "chaining"})) else 0.0
            score = (
                overlap * 2.0
                + (2.5 if sk.name.lower() in _SEED_SKILL_NAMES_LOW else 0.0)
                + direct_bonus
                + dot_pen
                + (1.5 if slot == "Weapon 1" else 0.0)
            )
            matches.append((score, sk.name, sk, wt, slot))
            break

    matches.sort(key=lambda x: (-x[0], x[1]))
    return [(m[2], m[3], m[4]) for m in matches[:limit]]


def _infer_profiles_for_blueprint(
    skill: GemInfo,
    class_name: str,
    tags: set[str],
    locked_keystones: list[str],
    stat_axis: str,
    giants_blood_shield: bool,
) -> tuple[str, str]:
    """Infer `(offense_profile, defense_profile)` cleanly from discovered mechanic tags."""
    sk_tags = set(skill.tags)
    ks_low = {k.lower() for k in locked_keystones}

    if "minion" in sk_tags:
        off_p = "minion_spirit"
    elif "crimson assault" in ks_low or ("bleed_scale" in tags and "attack" in sk_tags):
        off_p = "bleed"
    elif "poison_scale" in tags and ("attack" in sk_tags or "chaos" in sk_tags):
        off_p = "poison"
    elif "blackflame covenant" in ks_low:
        off_p = "ignite"
    elif ("ele_convert" in tags or "ailment_scale" in tags) and "attack" in sk_tags:
        off_p = "elemental_hit"
    elif "chaos" in sk_tags and "duration" in sk_tags and "spell" in sk_tags:
        off_p = "chaos_dot"
    elif "crit_scale" in tags or "pain attunement" in ks_low:
        off_p = "hit_crit"
    else:
        off_p = ""

    if "chaos inoculation" in ks_low:
        def_p = "ci_evasion_es" if class_name in ("Ranger", "Huntress", "Monk", "Shadow") else "ci_es"
    elif giants_blood_shield or stat_axis == "str_stack" or ("shield_scale" in tags and "block_scale" in tags):
        def_p = "life_armour"
    elif (
        stat_axis in ("int_stack", "mana_stack")
        or "eldritch battery" in ks_low
        or "mind over matter" in ks_low
        or ("es_scale" in tags and class_name in ("Sorceress", "Witch"))
    ):
        def_p = "es_hybrid"
    elif "hollow palm technique" in ks_low or stat_axis == "dex_stack":
        def_p = "evasion_es"
    else:
        def_p = ""

    return off_p, def_p


# ---------------------------------------------------------------------------
# Stage 1 Candidate Probe Generation
# ---------------------------------------------------------------------------


def _generate_candidate_probes(
    game_data: GameData,
    economy: EconomySnapshot,
    tier: BudgetTier,
    max_probes: int = 1200,
    db_path: DbInput = None,
    include_experimental: bool = False,
) -> list[dict[str, Any]]:
    """Build a diverse, budget-legal list of candidate black-box probes (0 PoB2 calls, <0.5s)."""
    skills = _select_representative_skills(game_data)
    asc_index = _index_ascendancies(game_data)
    keystones = _index_keystones(game_data)
    uniques = _index_budget_uniques(game_data, economy, tier)
    supports = _index_candidate_supports(
        game_data, economy, tier, include_experimental=include_experimental
    )
    two_h_maces, one_h_maces = _two_hand_and_one_hand_mace_bases(game_data)
    mechanic_edges = extract_all_mechanic_edges(
        game_data, db_path=db_path, include_experimental=include_experimental
    )

    # ONE BFS per class for all keystone shortest paths (<20ms)
    ks_id_set = {ks["id"] for ks in keystones}
    ks_paths: dict[tuple[int, int], list[int]] = {}
    for cls in game_data.classes.values():
        if cls.start_node_id not in game_data.main_graph:
            continue
        all_paths = nx.single_source_shortest_path(game_data.main_graph, cls.start_node_id)
        for kid in ks_id_set:
            p = all_paths.get(kid)
            if p:
                ks_paths[(cls.id, kid)] = list(p)

    # Precompute ascendancy picks with memoization
    asc_pick_cache: dict[tuple[str, frozenset[str], int], list[dict[str, Any]]] = {}

    def _pick_asc(skill: GemInfo, mtags: set[str], max_ascs: int = 2) -> list[dict[str, Any]]:
        ck = (skill.name, frozenset(mtags), max_ascs)
        hit = asc_pick_cache.get(ck)
        if hit is not None:
            return hit
        sk_tags = _skill_mechanic_tags(skill)
        is_min = "minion" in set(skill.tags)
        is_sp = "spell" in set(skill.tags)
        wt0 = (_skill_weapon_families(skill) or [""])[0]
        scored: list[tuple[float, str, dict[str, Any]]] = []
        for entry in asc_index:
            atags = entry["tags"]
            score = len(atags & mtags) * 3.0 + len(atags & sk_tags) * 1.2
            cname = entry["class_name"]
            if is_min and cname == "Witch":
                score += 2.5
            elif is_sp and cname in ("Sorceress", "Witch", "Druid", "Shadow"):
                score += 1.5
            elif wt0 == "Bow" and cname in ("Ranger", "Huntress", "Mercenary", "Duelist", "Shadow"):
                score += 1.8
            elif wt0 == "Crossbow" and cname in ("Mercenary", "Ranger", "Duelist"):
                score += 1.8
            elif wt0 == "Spear" and cname in ("Huntress", "Ranger", "Monk", "Duelist"):
                score += 1.8
            elif wt0 == "Quarterstaff" and cname in ("Monk", "Mercenary", "Shadow"):
                score += 1.8
            elif "Sword" in wt0 and cname in ("Duelist", "Ranger", "Huntress", "Warrior", "Shadow"):
                score += 2.2
            elif ("Dagger" in wt0 or "Claw" in wt0) and cname in ("Shadow", "Ranger", "Monk", "Duelist"):
                score += 2.2
            elif ("Mace" in wt0 or "Axe" in wt0 or "Flail" in wt0) and cname in ("Warrior", "Duelist", "Mercenary"):
                score += 1.8
            elif wt0 == "Talisman" and cname == "Druid":
                score += 1.8
            scored.append((score, entry["name"], entry))
        scored.sort(key=lambda x: (-x[0], x[1]))
        res = [x[2] for x in scored[:max_ascs]]
        asc_pick_cache[ck] = res
        return res

    # Precompute compatible skills ONCE per unique
    compat_cache_std: dict[str, list[tuple[GemInfo, str, str]]] = {}
    compat_cache_gb: dict[str, list[tuple[GemInfo, str, str]]] = {}
    compat_cache_dwd: dict[str, list[tuple[GemInfo, str, str]]] = {}
    for u in uniques:
        uname = u["name"]
        compat_cache_std[uname] = _compatible_skills_for_unique(
            u, skills, two_h_maces, one_h_maces, limit=5
        )
        if u["category"] == "shield":
            compat_cache_gb[uname] = _compatible_skills_for_unique(
                u, skills, two_h_maces, one_h_maces, giants_blood_shield=True, limit=2
            )
        if u["category"] in ("spear", "mace"):
            compat_cache_dwd[uname] = _compatible_skills_for_unique(
                u, skills, two_h_maces, one_h_maces, empty_offhand=True, limit=2
            )

    q_skills_hp = [
        s for s in skills
        if "attack" in set(s.tags)
        and any("staff" in w.lower() or "quarterstaff" in w.lower() for w in _skill_weapon_families(s))
    ][:2]
    m_skills_nt = [s for s in skills if "minion" in set(s.tags)][:2]
    ele_spells = [
        s for s in skills
        if "spell" in set(s.tags) and (set(s.tags) & {"lightning", "cold", "fire"})
    ]

    fam_probes: dict[str, list[dict[str, Any]]] = {
        "stat_stacker": [],
        "unique_keystone": [],
        "unique_unique": [],
        "unique_ascendancy": [],
        "unique_support": [],
        "energy_meta_chain": [],
        "conversion_chain": [],
        "skill_granting": [],
    }
    seen_probe_keys: set[tuple[Any, ...]] = set()

    def _add_probe(family: str, key: tuple[Any, ...], probe: dict[str, Any]) -> None:
        if key in seen_probe_keys:
            return
        seen_probe_keys.add(key)
        fam_probes[family].append(probe)

    # ------------------------------------------------------------------
    # Family 1: Stat-Stacker Probes (Uniques + Spirit Buffs like Archmage)
    # ------------------------------------------------------------------
    for u in uniques:
        if not u["stat_axes"]:
            continue
        is_direct_per = bool(re.search(r"per \d+\s+(?:total\s+)?(?:strength|dexterity|intelligence|mana)|%\s+of\s+(?:your\s+)?maximum mana|of maximum mana", u["active_text"]))
        is_offensive_stat = bool(re.search(r"damage.*per \d+|per \d+.*(?:damage|attack speed|cast speed|crit)|maximum mana.*damage|damage.*maximum mana", u["active_text"]))
        for axis in u["stat_axes"]:
            compat = compat_cache_std.get(u["name"], [])[:2]
            for sk, wt, slot in compat:
                ascs = _pick_asc(sk, u["tags"] | {axis, "attr_stack"}, max_ascs=1)
                for asc in ascs:
                    key = ("stat", u["name"], axis, asc["name"], sk.name)
                    prio = 8.0 if is_offensive_stat else (6.0 if is_direct_per else 2.5)
                    _add_probe("stat_stacker", key, {
                        "family": "stat_stacker",
                        "class_id": asc["class_info"].id,
                        "class_name": asc["class_name"],
                        "ascendancy_id": asc["asc_info"].id,
                        "ascendancy_name": asc["name"],
                        "start_node_id": asc["class_info"].start_node_id,
                        "skill_name": sk.name,
                        "weapon_type": wt,
                        "stat_axis": axis,
                        "piece_kind": "unique",
                        "piece_name": u["name"],
                        "piece_slot": slot,
                        "piece_raw": u["raw"],
                        "tags": sorted(u["tags"] | {axis}),
                        "priority": prio,
                    })

    for sp in supports:
        if not sp["is_spirit_buff"] or not sp["stat_axes"]:
            continue
        for axis in sp["stat_axes"]:
            added_sp = 0
            for sk in sorted(ele_spells, key=lambda g: (0 if g.name.lower() in _SEED_SKILL_NAMES_LOW else 1, g.name)):
                ascs = _pick_asc(sk, sp["tags"] | {axis}, max_ascs=1)
                for asc in ascs:
                    key = ("stat_sp", sp["name"], axis, asc["name"], sk.name)
                    _add_probe("stat_stacker", key, {
                        "family": "stat_stacker",
                        "class_id": asc["class_info"].id,
                        "class_name": asc["class_name"],
                        "ascendancy_id": asc["asc_info"].id,
                        "ascendancy_name": asc["name"],
                        "start_node_id": asc["class_info"].start_node_id,
                        "skill_name": sk.name,
                        "weapon_type": "Wand",
                        "stat_axis": axis,
                        "piece_kind": "spirit",
                        "piece_name": sp["name"],
                        "piece_slot": "",
                        "piece_raw": "",
                        "tags": sorted(sp["tags"] | {axis}),
                        "priority": 8.0,
                    })
                    added_sp += 1
                if added_sp >= 3:
                    break

    # ------------------------------------------------------------------
    # Family 2: Unique + Keystone (and Spirit Buff + Keystone)
    # ------------------------------------------------------------------
    for ks in keystones:
        kname = ks["name"]
        klow = kname.lower()
        ktags = ks["tags"]
        if not ktags:
            continue

        is_gb = klow == "giant's blood"
        is_hp = klow == "hollow palm technique"
        is_dwd = klow == "dance with death"
        is_nt = klow == "necromantic talisman"

        # Spirit Buff + Keystone (only when BOTH share a direct core scaling mechanic, e.g. Archmage + Eldritch Battery)
        for sp in supports:
            if not sp["is_spirit_buff"]:
                continue
            direct_overlap = (sp["tags"] & ktags) & {"mana_stack", "chaos_scale", "fire_scale", "minion_scale"}
            if not direct_overlap:
                continue
            if klow in ("dance with death", "hollow palm technique", "giant's blood", "necromantic talisman", "lord of the wilds", "conduit"):
                continue
            added_sk = 0
            for sk in sorted(ele_spells, key=lambda g: (0 if g.name.lower() in _SEED_SKILL_NAMES_LOW else 1, g.name)):
                ascs = _pick_asc(sk, sp["tags"] | ktags, max_ascs=1)
                for asc in ascs:
                    path = ks_paths.get((asc["class_info"].id, ks["id"]))
                    if not path:
                        continue
                    key = ("sp_ks", sp["name"], kname, asc["name"], sk.name)
                    _add_probe("unique_keystone", key, {
                        "family": "unique_keystone",
                        "subkind": "spirit_keystone",
                        "class_id": asc["class_info"].id,
                        "class_name": asc["class_name"],
                        "ascendancy_id": asc["asc_info"].id,
                        "ascendancy_name": asc["name"],
                        "start_node_id": asc["class_info"].start_node_id,
                        "skill_name": sk.name,
                        "weapon_type": "Wand",
                        "spirit_name": sp["name"],
                        "keystone_id": ks["id"],
                        "keystone_name": kname,
                        "keystone_path": path,
                        "tags": sorted(direct_overlap),
                        "priority": 8.0,
                    })
                    added_sk += 1
                if added_sk >= 2:
                    break

        for u in uniques:
            if is_gb and u["category"] != "shield":
                continue
            if is_nt and u["category"] != "amulet":
                continue
            if is_hp and u["category"] not in ("body", "helmet", "gloves", "boots"):
                continue
            if is_dwd and u["category"] not in ("spear", "mace"):
                continue

            bridge = _tags_bridge(u["tags"], ktags)
            if is_nt and (u["tags"] & {"crit_scale", "ailment_scale", "ele_convert", "minion_scale", "chaos_scale", "attr_stack"}):
                bridge = bridge | {"minion_scale"}
            if is_gb:
                bridge = bridge | {"shield_scale"}
            if is_hp and (u["tags"] & {"evasion_scale", "es_scale", "int_stack", "dex_stack", "empty_offhand"}):
                bridge = bridge | {"empty_offhand"}
            if not bridge:
                continue

            if is_gb:
                compat = compat_cache_gb.get(u["name"], [])[:2]
            elif is_dwd:
                compat = compat_cache_dwd.get(u["name"], [])[:2]
            elif is_hp:
                slot_hp = _slot_compatible(u["category"], "Quarterstaff", base=u["base"], raw=u["raw"])
                compat = [(s, "Quarterstaff", slot_hp) for s in q_skills_hp if slot_hp]
            elif is_nt:
                compat = [(s, "Sceptre", "Amulet") for s in m_skills_nt]
            else:
                compat = compat_cache_std.get(u["name"], [])[:2]

            for sk, wt, slot in compat[:2]:
                if klow == "blackflame covenant" and not ("fire" in set(sk.tags) and "spell" in set(sk.tags)):
                    continue
                if klow == "crimson assault" and "attack" not in set(sk.tags):
                    continue
                ascs = _pick_asc(sk, u["tags"] | ktags, max_ascs=1)
                for asc in ascs:
                    path = ks_paths.get((asc["class_info"].id, ks["id"]))
                    if not path or len(path) > 75:
                        continue
                    core_hits = len(bridge & _CORE_MECHANIC_TAGS)
                    spec_bonus = 0.0
                    if is_gb:
                        # Favor high-armour/block shields (Tower Shields, Life-on-Block, Lucky Block)
                        if "block_scale" in u["tags"]:
                            spec_bonus += 2.5
                        if "tower shield" in u["base"].lower() or "recover" in u["active_text"] or "lucky" in u["active_text"]:
                            spec_bonus += 2.0
                    if is_nt and (u["tags"] & {"crit_scale", "ailment_scale"}):
                        spec_bonus += 2.5
                    if "life_cost" in bridge or "mana_stack" in bridge or "low_life" in bridge:
                        spec_bonus += 1.5
                    prio = min(4.0, float(core_hits)) + (
                        4.0 if (is_gb or is_nt or is_hp or "life_cost" in bridge or "mana_stack" in bridge or "low_life" in bridge) else 0.0
                    ) + spec_bonus
                    key = ("u_ks", u["name"], kname, asc["name"], sk.name)
                    _add_probe("unique_keystone", key, {
                        "family": "unique_keystone",
                        "subkind": "unique_keystone",
                        "class_id": asc["class_info"].id,
                        "class_name": asc["class_name"],
                        "ascendancy_id": asc["asc_info"].id,
                        "ascendancy_name": asc["name"],
                        "start_node_id": asc["class_info"].start_node_id,
                        "skill_name": sk.name,
                        "weapon_type": wt,
                        "unique_name": u["name"],
                        "unique_slot": slot,
                        "unique_raw": u["raw"],
                        "keystone_id": ks["id"],
                        "keystone_name": kname,
                        "keystone_path": path,
                        "empty_offhand": is_dwd,
                        "giants_blood_shield": is_gb,
                        "hollow_palm": is_hp,
                        "tags": sorted(bridge),
                        "priority": prio,
                    })

    # ------------------------------------------------------------------
    # Family 3: Pairwise Unique + Unique (Distinct slots, core mechanic bridge)
    # ------------------------------------------------------------------
    sig_uniques = [
        u for u in uniques
        if u["stat_axes"] or (u["tags"] & _CORE_MECHANIC_TAGS)
    ]
    sig_uniques.sort(
        key=lambda u: (
            -(len(u["stat_axes"]) * 4 + len(u["tags"] & _CORE_MECHANIC_TAGS)),
            u["price"],
            u["name"],
        )
    )
    sig_uniques = sig_uniques[:80]

    for i in range(len(sig_uniques)):
        ua = sig_uniques[i]
        compat_a = compat_cache_std.get(ua["name"], [])
        if not compat_a:
            continue
        for j in range(i + 1, len(sig_uniques)):
            ub = sig_uniques[j]
            if ua["price"] + ub["price"] > tier.max_divines:
                continue
            if ua["category"] == ub["category"] and ua["category"] != "ring":
                continue
            bridge = _tags_bridge(ua["tags"], ub["tags"])
            core_bridge = bridge & _CORE_MECHANIC_TAGS
            if not core_bridge:
                continue

            for sk, wt, slot_a in compat_a:
                slot_b = _slot_compatible(
                    ub["category"], wt, base=ub["base"], raw=ub["raw"],
                    two_hand_mace_bases=two_h_maces, one_hand_mace_bases=one_h_maces,
                )
                if not slot_b:
                    continue
                if slot_a == slot_b:
                    if slot_a == "Ring 1":
                        slot_b = "Ring 2"
                    else:
                        continue
                # Ensure ub's attack/spell/minion scope matches sk
                if "minion_scale" in ub["tags"] and "minion" not in set(sk.tags) and not (ub["tags"] - {"minion_scale", "es_scale", "chaos_scale"}):
                    continue
                if "minion" in set(sk.tags) and "minion_scale" not in (ua["tags"] | ub["tags"]):
                    continue
                if "spell" in set(sk.tags) and "attack" in ub["active_text"] and "spell" not in ub["active_text"]:
                    continue

                ascs = _pick_asc(sk, ua["tags"] | ub["tags"], max_ascs=1)
                if not ascs:
                    continue
                asc = ascs[0]
                has_synergy_axis = bool(
                    (ua["stat_axes"] and (ub["stat_axes"] or "attr_stack" in ub["tags"] or "mana_stack" in ub["tags"]))
                    or (ub["stat_axes"] and ("attr_stack" in ua["tags"] or "mana_stack" in ua["tags"]))
                    or ({"ele_convert", "ailment_scale"} <= bridge)
                    or ("spell_to_attack" in bridge)
                    or ("quiver_scale" in bridge)
                    or ("ring_scale" in bridge)
                )
                prio = min(4.0, float(len(core_bridge))) + (3.0 if has_synergy_axis else 0.0)
                pair_names = sorted([ua["name"], ub["name"]])
                key = ("u_u", pair_names[0], pair_names[1], asc["name"], sk.name)
                _add_probe("unique_unique", key, {
                    "family": "unique_unique",
                    "class_id": asc["class_info"].id,
                    "class_name": asc["class_name"],
                    "ascendancy_id": asc["asc_info"].id,
                    "ascendancy_name": asc["name"],
                    "start_node_id": asc["class_info"].start_node_id,
                    "skill_name": sk.name,
                    "weapon_type": wt,
                    "unique_a_name": ua["name"],
                    "unique_a_slot": slot_a,
                    "unique_a_raw": ua["raw"],
                    "unique_b_name": ub["name"],
                    "unique_b_slot": slot_b,
                    "unique_b_raw": ub["raw"],
                    "tags": sorted(bridge),
                    "priority": prio,
                })
                break

    # ------------------------------------------------------------------
    # Family 4: Unique + Ascendancy Notable
    # ------------------------------------------------------------------
    for asc in asc_index:
        for notable in asc["notables"]:
            ntags = notable["tags"]
            if not (ntags & _CORE_MECHANIC_TAGS):
                continue
            for u in sig_uniques:
                bridge = _tags_bridge(u["tags"], ntags)
                core_b = bridge & _CORE_MECHANIC_TAGS
                if not core_b:
                    continue
                compat = compat_cache_std.get(u["name"], [])[:1]
                if not compat:
                    continue
                sk, wt, slot = compat[0]
                prio = min(4.0, float(len(core_b))) + (
                    3.0 if ({"life_cost", "poison_scale", "bleed_scale", "mana_stack", "attr_stack", "str_stack", "int_stack"} & core_b) else 0.0
                )
                key = ("u_asc", u["name"], asc["name"], notable["name"], sk.name)
                _add_probe("unique_ascendancy", key, {
                    "family": "unique_ascendancy",
                    "class_id": asc["class_info"].id,
                    "class_name": asc["class_name"],
                    "ascendancy_id": asc["asc_info"].id,
                    "ascendancy_name": asc["name"],
                    "start_node_id": asc["class_info"].start_node_id,
                    "skill_name": sk.name,
                    "weapon_type": wt,
                    "unique_name": u["name"],
                    "unique_slot": slot,
                    "unique_raw": u["raw"],
                    "notable_name": notable["name"],
                    "notable_path": notable["path"],
                    "tags": sorted(bridge),
                    "priority": prio,
                })

    # ------------------------------------------------------------------
    # Family 5: Unique + Lineage / Build-Defining Support
    # ------------------------------------------------------------------
    for sp in supports:
        if sp["is_spirit_buff"]:
            continue
        stags = sp["tags"]
        if not (stags & _CORE_MECHANIC_TAGS):
            continue
        for u in sig_uniques:
            bridge = _tags_bridge(u["tags"], stags)
            core_b = bridge & _CORE_MECHANIC_TAGS
            if not core_b:
                continue
            compat = compat_cache_std.get(u["name"], [])[:1]
            if not compat:
                continue
            sk, wt, slot = compat[0]
            ascs = _pick_asc(sk, u["tags"] | stags, max_ascs=1)
            if not ascs:
                continue
            asc = ascs[0]
            prio = min(4.0, float(len(core_b))) + (3.0 if ("life_cost" in core_b or sp["is_lineage"]) else 0.0)
            key = ("u_sup", u["name"], sp["name"], asc["name"], sk.name)
            _add_probe("unique_support", key, {
                "family": "unique_support",
                "class_id": asc["class_info"].id,
                "class_name": asc["class_name"],
                "ascendancy_id": asc["asc_info"].id,
                "ascendancy_name": asc["name"],
                "start_node_id": asc["class_info"].start_node_id,
                "skill_name": sk.name,
                "weapon_type": wt,
                "unique_name": u["name"],
                "unique_slot": slot,
                "unique_raw": u["raw"],
                "support_name": sp["name"],
                "support_id": sp["gem"].id,
                "rule_ids": list(sp.get("rule_ids") or []),
                "rule_tier": int(sp.get("rule_tier", 1)),
                "tags": sorted(bridge),
                "priority": prio,
            })

    # ------------------------------------------------------------------
    # Family 6: Energy Meta Chains (Driver -> Energy Meta Host -> Triggerable Spell)
    # ------------------------------------------------------------------
    uniques_by_low = {u["name"].lower(): u for u in uniques}
    raw_uniques_by_low = {
        str(u.get("name", "")).strip().lower(): u
        for u in game_data.uniques
        if str(u.get("name", "")).strip() and str(u.get("raw", "")).strip()
    }
    ks_by_low = {k["name"].lower(): k for k in keystones}
    asc_by_low = {a["name"].lower(): a for a in asc_index}
    allow_lineage = is_lineage_allowed_for_tier(tier.name, tier.character_level)
    max_u_price = min(tier.max_divines, tier.max_unique_divines) if (tier.allow_uniques and not tier.is_ssf) else -1.0

    for edge in mechanic_edges:
        if edge.kind != "ailment_crit_to_energy_meta":
            continue
        if edge.tier == 2 and not include_experimental:
            continue
        if edge.tier == 3:
            continue
        driver = game_data.gems_by_name.get(edge.source_name)
        host = game_data.gems_by_name.get(edge.bridge_name)
        payload = game_data.gems_by_name.get(edge.target_name)
        if driver is None or host is None or payload is None:
            continue
        if (
            driver.unlock_level > tier.character_level
            or host.unlock_level > tier.character_level
            or payload.unlock_level > tier.character_level
        ):
            continue
        if not include_experimental and not edge.metadata.get("payload_is_pob_supported", False):
            continue
        ascs = _pick_asc(driver, _skill_mechanic_tags(driver) | {"ailment_scale", "crit_scale"}, max_ascs=1)
        if not ascs:
            continue
        asc = ascs[0]
        wt = (_skill_weapon_families(driver) or ["Wand"])[0]
        cast_ms = int(edge.metadata.get("payload_cast_time_ms", 0) or 0)
        prio = (
            min(4.0, cast_ms / 600.0)
            + (3.0 if edge.tier == 1 else 0.5)
            + (2.0 if edge.metadata.get("payload_is_pob_supported") else 0.0)
        )
        key = ("emeta", driver.name, host.name, payload.name, asc["name"])
        pl_sups = [
            {"id": s.id, "name": s.name, "level": 1, "quality": 0}
            for s in game_data.get_compatible_supports(payload, max_level=tier.character_level, limit=3, allow_lineage=False)
        ]
        _add_probe("energy_meta_chain", key, {
            "family": "energy_meta_chain",
            "class_id": asc["class_info"].id,
            "class_name": asc["class_name"],
            "ascendancy_id": asc["asc_info"].id,
            "ascendancy_name": asc["name"],
            "start_node_id": asc["class_info"].start_node_id,
            "skill_name": driver.name,
            "weapon_type": wt,
            "trigger_host": host.name,
            "trigger_host_id": host.id,
            "trigger_payload": payload.name,
            "trigger_payload_id": payload.id,
            "payload_supports": pl_sups,
            "payload_cast_time_ms": cast_ms,
            "rule_ids": list(edge.rule_ids),
            "rule_tier": int(edge.tier),
            "tags": sorted(_skill_mechanic_tags(driver) | {"ailment_scale", "crit_scale"}),
            "priority": prio,
        })

    # ------------------------------------------------------------------
    # Family 7: Damage Conversion & Cross-Ailment Chains
    # ------------------------------------------------------------------
    for edge in mechanic_edges:
        if edge.kind != "conversion_to_ailment_consumer":
            continue
        if edge.tier == 2 and not include_experimental:
            continue
        if edge.tier == 3:
            continue
        compat_names = list(edge.metadata.get("compatible_skills") or ())
        if not compat_names:
            continue
        unlocked_ails = [str(a) for a in (edge.metadata.get("unlocked_ailments") or ())]
        target_elem = str(edge.metadata.get("target_element") or "")

        if edge.source_kind == "unique":
            u = uniques_by_low.get(edge.source_name.lower())
            if u is None:
                continue
            for sk_nm in compat_names[:2]:
                sk = game_data.active_gems_by_name.get(sk_nm) or game_data.gems_by_name.get(sk_nm)
                if sk is None or sk.unlock_level > tier.character_level:
                    continue
                matched_wt, matched_slot = "", ""
                for wt in _skill_weapon_families(sk):
                    sl = _slot_compatible(
                        u["category"], wt, base=u["base"], raw=u["raw"],
                        two_hand_mace_bases=two_h_maces, one_hand_mace_bases=one_h_maces,
                    )
                    if sl:
                        matched_wt, matched_slot = wt, sl
                        break
                if not matched_slot:
                    continue
                ascs = _pick_asc(sk, u["tags"] | {"ele_convert", "ailment_scale"}, max_ascs=1)
                if not ascs:
                    continue
                asc = ascs[0]
                prio = 6.5 if edge.target_kind == "ailment" else (5.5 if edge.target_name in energy_trigger.HOSTS else 4.0)
                if edge.tier == 2:
                    prio *= 0.6
                key = ("conv_u", u["name"], edge.target_kind, edge.target_name, asc["name"], sk.name)
                _add_probe("conversion_chain", key, {
                    "family": "conversion_chain",
                    "subkind": "unique_conversion",
                    "class_id": asc["class_info"].id,
                    "class_name": asc["class_name"],
                    "ascendancy_id": asc["asc_info"].id,
                    "ascendancy_name": asc["name"],
                    "start_node_id": asc["class_info"].start_node_id,
                    "skill_name": sk.name,
                    "weapon_type": matched_wt,
                    "unique_name": u["name"],
                    "unique_slot": matched_slot,
                    "unique_raw": u["raw"],
                    "target_kind": edge.target_kind,
                    "target_name": edge.target_name,
                    "target_element": target_elem,
                    "unlocked_ailments": unlocked_ails,
                    "trigger_host": edge.target_name if edge.target_name in energy_trigger.HOSTS else "",
                    "rule_ids": list(edge.rule_ids),
                    "rule_tier": int(edge.tier),
                    "tags": sorted(u["tags"] | {"ele_convert", "ailment_scale"}),
                    "priority": prio,
                })
        elif edge.source_kind == "keystone":
            ks = ks_by_low.get(edge.source_name.lower())
            if ks is None:
                continue
            for sk_nm in compat_names[:2]:
                sk = game_data.active_gems_by_name.get(sk_nm) or game_data.gems_by_name.get(sk_nm)
                if sk is None or sk.unlock_level > tier.character_level:
                    continue
                ascs = _pick_asc(sk, ks["tags"] | {"ele_convert", "ailment_scale"}, max_ascs=1)
                if not ascs:
                    continue
                asc = ascs[0]
                path = ks_paths.get((asc["class_info"].id, ks["id"]))
                if not path or len(path) > 75:
                    continue
                wt = (_skill_weapon_families(sk) or ["Wand"])[0]
                prio = 7.0 if edge.target_kind == "ailment" else 5.0
                if edge.tier == 2:
                    prio *= 0.6
                key = ("conv_ks", ks["name"], edge.target_kind, edge.target_name, asc["name"], sk.name)
                _add_probe("conversion_chain", key, {
                    "family": "conversion_chain",
                    "subkind": "keystone_conversion",
                    "class_id": asc["class_info"].id,
                    "class_name": asc["class_name"],
                    "ascendancy_id": asc["asc_info"].id,
                    "ascendancy_name": asc["name"],
                    "start_node_id": asc["class_info"].start_node_id,
                    "skill_name": sk.name,
                    "weapon_type": wt,
                    "keystone_id": ks["id"],
                    "keystone_name": ks["name"],
                    "keystone_path": path,
                    "target_kind": edge.target_kind,
                    "target_name": edge.target_name,
                    "target_element": target_elem,
                    "unlocked_ailments": unlocked_ails,
                    "trigger_host": edge.target_name if edge.target_name in energy_trigger.HOSTS else "",
                    "rule_ids": list(edge.rule_ids),
                    "rule_tier": int(edge.tier),
                    "tags": sorted(ks["tags"] | {"ele_convert", "ailment_scale"}),
                    "priority": prio,
                })

    # ------------------------------------------------------------------
    # Family 8: Skill-Granting Supports, Ascendancy Notables & Uniques
    # ------------------------------------------------------------------
    for edge in mechanic_edges:
        if edge.kind not in ("skill_granting_support", "skill_granting_ascendancy", "skill_granting_item"):
            continue
        if edge.tier == 2 and not include_experimental:
            continue
        if edge.tier == 3:
            continue

        if edge.kind == "skill_granting_support":
            sup = game_data.support_gems_by_name.get(edge.source_name)
            if sup is None or sup.unlock_level > tier.character_level:
                continue
            if sup.is_lineage:
                if not allow_lineage or price_of_lineage_support(sup.name, economy=economy) > tier.max_divines:
                    continue
            host_names = list(edge.metadata.get("compatible_host_skills") or ())
            host_gems = [
                g for nm in host_names
                if (g := game_data.gems_by_name.get(nm)) is not None and g.unlock_level <= tier.character_level
            ][:2]
            if not host_gems:
                host_gems = [s for s in skills if game_data.can_support_gem(s, sup)][:2]
            for host_gem in host_gems:
                ascs = _pick_asc(host_gem, _skill_mechanic_tags(host_gem), max_ascs=1)
                if not ascs:
                    continue
                asc = ascs[0]
                wt = (_skill_weapon_families(host_gem) or ["Wand"])[0]
                prio = 8.0 if edge.tier == 1 else 3.0
                key = ("sg_sup", sup.name, edge.bridge_name, asc["name"], host_gem.name)
                _add_probe("skill_granting", key, {
                    "family": "skill_granting",
                    "subkind": "skill_granting_support",
                    "class_id": asc["class_info"].id,
                    "class_name": asc["class_name"],
                    "ascendancy_id": asc["asc_info"].id,
                    "ascendancy_name": asc["name"],
                    "start_node_id": asc["class_info"].start_node_id,
                    "skill_name": host_gem.name,
                    "weapon_type": wt,
                    "support_name": sup.name,
                    "support_id": sup.id,
                    "granted_skill": edge.bridge_name,
                    "rule_ids": list(edge.rule_ids),
                    "rule_tier": int(edge.tier),
                    "tags": sorted(_skill_mechanic_tags(host_gem)),
                    "priority": prio,
                })

        elif edge.kind == "skill_granting_ascendancy":
            asc_nm = str(edge.metadata.get("ascendancy_name") or "")
            asc = asc_by_low.get(asc_nm.lower())
            if asc is None:
                continue
            nid = edge.metadata.get("node_id")
            notable_path: list[int] = []
            for nb in asc["notables"]:
                if nb["name"].lower() == edge.source_name.lower() or (nid is not None and nb["id"] == int(nid)):
                    notable_path = list(nb["path"])
                    break
            if not notable_path and nid is not None:
                ag = game_data.ascendancy_graphs.get(asc["name"])
                s_nid = asc["asc_info"].start_node_id
                if ag is not None and s_nid is not None and s_nid in ag and int(nid) in ag:
                    try:
                        notable_path = list(nx.shortest_path(ag, s_nid, int(nid)))
                    except nx.NetworkXNoPath:
                        notable_path = []
            if not notable_path:
                continue
            driver_gem: GemInfo | None = None
            if edge.target_kind == "skill" and edge.target_name.lower() != edge.bridge_name.lower():
                driver_gem = game_data.gems_by_name.get(edge.target_name)
            if driver_gem is None:
                for cand_nm in edge.metadata.get("compatible_drivers") or ():
                    cand_g = game_data.gems_by_name.get(cand_nm)
                    if cand_g is not None and cand_g.unlock_level <= tier.character_level:
                        driver_gem = cand_g
                        break
            if driver_gem is None and skills:
                driver_gem = skills[0]
            if driver_gem is None or driver_gem.unlock_level > tier.character_level:
                continue
            wt = (_skill_weapon_families(driver_gem) or ["Wand"])[0]
            prio = 8.5 if edge.tier == 1 else 3.0
            key = ("sg_asc", asc["name"], edge.source_name, edge.bridge_name, driver_gem.name)
            _add_probe("skill_granting", key, {
                "family": "skill_granting",
                "subkind": "skill_granting_ascendancy",
                "class_id": asc["class_info"].id,
                "class_name": asc["class_name"],
                "ascendancy_id": asc["asc_info"].id,
                "ascendancy_name": asc["name"],
                "start_node_id": asc["class_info"].start_node_id,
                "skill_name": driver_gem.name,
                "weapon_type": wt,
                "notable_name": edge.source_name,
                "required_ascendancy_notable": edge.source_name,
                "notable_path": notable_path,
                "granted_skill": edge.bridge_name,
                "rule_ids": list(edge.rule_ids),
                "rule_tier": int(edge.tier),
                "tags": sorted(_skill_mechanic_tags(driver_gem)),
                "priority": prio,
            })

        elif edge.kind == "skill_granting_item":
            if max_u_price < 0.0:
                continue
            u_raw = raw_uniques_by_low.get(edge.source_name.lower())
            if u_raw is None:
                continue
            u_price = economy.price_of_unique(str(u_raw["name"]))
            if u_price > max_u_price:
                continue
            cat = str(u_raw.get("category", "")).strip().lower()
            base = str(u_raw.get("base", "")).strip()
            raw_txt = str(u_raw.get("raw", ""))
            chosen: tuple[GemInfo, str, str] | None = None
            for sk in skills:
                for wt in _skill_weapon_families(sk):
                    sl = _slot_compatible(
                        cat, wt, base=base, raw=raw_txt,
                        two_hand_mace_bases=two_h_maces, one_hand_mace_bases=one_h_maces,
                    )
                    if sl:
                        chosen = (sk, wt, sl)
                        break
                if chosen is not None:
                    break
            if chosen is None:
                continue
            sk, wt, slot = chosen
            ascs = _pick_asc(sk, _skill_mechanic_tags(sk), max_ascs=1)
            if not ascs:
                continue
            asc = ascs[0]
            prio = 7.5 if edge.tier == 1 else (3.5 if edge.metadata.get("is_item_main_skill") else 2.0)
            key = ("sg_item", str(u_raw["name"]), edge.bridge_name, asc["name"], sk.name)
            _add_probe("skill_granting", key, {
                "family": "skill_granting",
                "subkind": "skill_granting_item",
                "class_id": asc["class_info"].id,
                "class_name": asc["class_name"],
                "ascendancy_id": asc["asc_info"].id,
                "ascendancy_name": asc["name"],
                "start_node_id": asc["class_info"].start_node_id,
                "skill_name": sk.name,
                "weapon_type": wt,
                "unique_name": str(u_raw["name"]),
                "unique_slot": slot,
                "unique_raw": raw_txt,
                "granted_skill": edge.bridge_name,
                "rule_ids": list(edge.rule_ids),
                "rule_tier": int(edge.tier),
                "tags": sorted(_skill_mechanic_tags(sk)),
                "priority": prio,
            })

    # ------------------------------------------------------------------
    # Balanced Quota Allocation across all 8 families up to `max_probes`
    # ------------------------------------------------------------------
    family_shares: dict[str, float] = {
        "stat_stacker": 0.16,
        "unique_keystone": 0.20,
        "unique_unique": 0.17,
        "unique_ascendancy": 0.10,
        "unique_support": 0.09,
        "energy_meta_chain": 0.10,
        "conversion_chain": 0.10,
        "skill_granting": 0.08,
    }
    for plist in fam_probes.values():
        plist.sort(key=lambda p: (-float(p.get("priority", 0.0)), str(p.get("skill_name", "")), str(p.get("ascendancy_name", ""))))

    ordered_by_fam: dict[str, list[dict[str, Any]]] = {}
    for fam in family_shares:
        plist = fam_probes[fam]
        buckets_by_piece: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in plist:
            if fam == "unique_keystone":
                pkey = str(p.get("keystone_name", ""))
            elif fam == "unique_ascendancy":
                pkey = f"{p.get('ascendancy_name', '')}:{p.get('notable_name', '')}"
            elif fam == "unique_support":
                pkey = str(p.get("support_name", ""))
            elif fam == "stat_stacker":
                pkey = f"{p.get('piece_name', '')}:{p.get('stat_axis', '')}"
            elif fam == "energy_meta_chain":
                pkey = f"{p.get('trigger_host', '')}:{p.get('trigger_payload', '')}"
            elif fam == "conversion_chain":
                pkey = str(p.get("unique_name") or p.get("keystone_name") or "")
            elif fam == "skill_granting":
                pkey = f"{p.get('subkind', '')}:{p.get('support_name') or p.get('notable_name') or p.get('unique_name') or ''}"
            else:
                pkey = str(p.get("unique_a_name", ""))
            buckets_by_piece[pkey].append(p)
        ordered_fam: list[dict[str, Any]] = []
        round_idx = 0
        while len(ordered_fam) < len(plist):
            added_any = False
            for pk in buckets_by_piece:
                b = buckets_by_piece[pk]
                if round_idx < len(b):
                    ordered_fam.append(b[round_idx])
                    added_any = True
            if not added_any:
                break
            round_idx += 1
        ordered_by_fam[fam] = ordered_fam

    selected: list[dict[str, Any]] = []
    leftovers: list[dict[str, Any]] = []
    non_empty_fams = [fam for fam in family_shares if ordered_by_fam[fam]]
    if non_empty_fams:
        # Allocate proportional quotas whose sum stays within max_probes even for small max_probes
        raw_quotas = {fam: max(1, int(round(max_probes * family_shares[fam]))) for fam in non_empty_fams}
        while sum(raw_quotas.values()) > max_probes:
            largest = max(non_empty_fams, key=lambda f: (raw_quotas[f], family_shares[f]))
            if raw_quotas[largest] <= 1:
                break
            raw_quotas[largest] -= 1
        for fam in non_empty_fams:
            q = raw_quotas[fam]
            ordered_fam = ordered_by_fam[fam]
            selected.extend(ordered_fam[:q])
            leftovers.extend(ordered_fam[q:])

    if len(selected) < max_probes and leftovers:
        leftovers.sort(key=lambda p: -float(p.get("priority", 0.0)))
        selected.extend(leftovers[: max_probes - len(selected)])

    return selected[:max_probes]


# ---------------------------------------------------------------------------
# Stage 2 — Lightweight Screening Skeleton & Parallel Black-Box Probing
# ---------------------------------------------------------------------------


def _build_screening_contexts(
    game_data: GameData,
    probes: list[dict[str, Any]],
    tier: BudgetTier,
) -> dict[tuple[str, str, str, bool, bool], dict[str, Any]]:
    """Pre-build lightweight Lv95 screening gear + 5-link skill skeletons once in main process."""
    contexts: dict[tuple[str, str, str, bool, bool], dict[str, Any]] = {}
    for p in probes:
        asc_name = str(p["ascendancy_name"])
        sk_name = str(p["skill_name"])
        wt = str(p["weapon_type"])
        empty_oh = bool(p.get("empty_offhand", False))
        gb_sh = bool(p.get("giants_blood_shield", False))
        ckey = (asc_name, sk_name, wt, empty_oh, gb_sh)
        if ckey in contexts:
            continue
        gem = game_data.active_gems_by_name.get(sk_name) or game_data.gems_by_name.get(sk_name)
        if gem is None:
            continue
        gear: GearPlan = synthesize_gear_plan(
            game_data=game_data,
            main_gem=gem,
            tier_name=tier.rare_tier,
            char_level=95,
            ascendancy_name=asc_name,
            empty_offhand=empty_oh,
            giants_blood_shield=gb_sh,
            weapon_type_override=wt,
        )
        compat_sups = game_data.get_compatible_supports(
            gem, max_level=95, limit=14, allow_lineage=False
        )
        picked_sups: list[dict[str, Any]] = []
        used_names: set[str] = set()
        sup_limit = max(4, min(5, int(tier.support_slots)))
        for sg in compat_sups:
            if len(picked_sups) >= sup_limit:
                break
            if sg.name.lower() in used_names:
                continue
            used_names.add(sg.name.lower())
            picked_sups.append({"id": sg.id, "name": sg.name, "level": 1, "quality": 0})

        is_minion = "minion" in set(gem.tags)
        is_totem_2 = bool(gem.has_second_effect and "totem" in set(gem.tags))
        main_entry: dict[str, Any] = {
            "id": gem.id,
            "name": gem.name,
            "level": tier.gem_level,
            "quality": tier.gem_quality,
            "count": 8 if is_minion else 1,
        }
        main_group: dict[str, Any] = {
            "label": "Main Skill",
            "enabled": True,
            "includeInFullDPS": True,
            "mainActiveSkill": 2 if is_totem_2 else 1,
            "gems": [main_entry, *picked_sups],
        }
        if is_minion:
            main_group["autoBestMinionSkill"] = True

        contexts[ckey] = {
            "items": list(gear.items),
            "main_group": main_group,
            "skill_tags": list(gem.tags),
        }
    return contexts


def _replace_item_slot(items: list[dict[str, str]], slot: str, raw: str) -> list[dict[str, str]]:
    out = [dict(it) for it in items if it.get("slot") != slot]
    out.append({"slot": slot, "raw": raw})
    return out


def _drop_item_slots(items: list[dict[str, str]], slots: tuple[str, ...]) -> list[dict[str, str]]:
    s_set = set(slots)
    return [dict(it) for it in items if it.get("slot") not in s_set]


def _inject_screening_mod(
    items: list[dict[str, str]],
    mod_line: str,
    avoid_slots: tuple[str, ...] = (),
) -> list[dict[str, str]]:
    """Inject a synthetic Stage-2-only mod onto a non-probed rare slot (NEVER exported!)."""
    out = [dict(it) for it in items]
    avoid = set(avoid_slots)
    for pref in ("Boots", "Belt", "Ring 2", "Helmet", "Gloves", "Amulet", "Ring 1", "Body Armour"):
        if pref in avoid:
            continue
        for it in out:
            if it.get("slot") == pref:
                it["raw"] = f"{it['raw']}\n{mod_line}"
                return out
    if out:
        out[0]["raw"] = f"{out[0]['raw']}\n{mod_line}"
    return out


_DISCOVERY_WORKER: PoBWorker | None = None


def _get_discovery_worker() -> PoBWorker:
    global _DISCOVERY_WORKER
    if _DISCOVERY_WORKER is None:
        _DISCOVERY_WORKER = PoBWorker()
    return _DISCOVERY_WORKER


def _eval_with_honest_ailments(
    worker: PoBWorker,
    spec: dict[str, Any],
    check_ailments: bool,
) -> EvaluationResult:
    """Evaluate a screening spec; if probing ailment/conversion combos, enable ONLY genuinely inflicted ailments."""
    res = worker.evaluate_spec(spec)
    if not res.ok or not check_ailments:
        return res
    blob = " ".join(str(it.get("raw", "")) for it in (spec.get("items") or ())).lower()
    if "cannot inflict elemental ailments" in blob:
        return res
    cfg = dict(spec.get("config") or HONEST_BOSS_CONFIG)
    changed = False
    if res.stats.shock_chance > 0.0 and not cfg.get("conditionEnemyShocked"):
        cfg["conditionEnemyShocked"] = True
        changed = True
    if res.stats.ignite_chance > 0.0 and not cfg.get("conditionEnemyIgnited"):
        cfg["conditionEnemyIgnited"] = True
        changed = True
    if (
        res.stats.freeze_buildup_avg > 0.0
        or "converted to cold damage" in blob
        or "as extra cold damage" in blob
    ) and not cfg.get("conditionEnemyChilled"):
        cfg["conditionEnemyChilled"] = True
        changed = True
    if not changed:
        return res
    spec2 = dict(spec, config=cfg)
    res2 = worker.evaluate_spec(spec2)
    return res2 if res2.ok else res


def _run_probe_chunk(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Worker entrypoint: evaluate a batch of probes sharing contexts on a persistent PoBWorker."""
    worker = _get_discovery_worker()
    probes: list[dict[str, Any]] = payload["probes"]
    contexts: dict[str, dict[str, Any]] = payload["contexts"]
    tier_name: str = payload["tier_name"]
    min_synergy: float = float(payload["min_synergy"])
    spirit_gem_ids: dict[str, str] = payload["spirit_gem_ids"]

    eval_cache: dict[tuple[Any, ...], tuple[float, float]] = {}

    def _eval_cached(
        cache_key: tuple[Any, ...],
        spec: dict[str, Any],
        check_ailments: bool = False,
    ) -> tuple[float, float]:
        hit = eval_cache.get(cache_key)
        if hit is not None:
            return hit
        res = _eval_with_honest_ailments(worker, spec, check_ailments=check_ailments)
        val = (
            float(res.stats.effective_dps) if res.ok else 0.0,
            float(res.stats.total_ehp) if res.ok else 0.0,
        )
        eval_cache[cache_key] = val
        return val

    def _eval_pair_tree_fast(
        base_key: tuple[Any, ...],
        ks_key: tuple[Any, ...],
        spec_base: dict[str, Any],
        cls_id: int,
        asc_id: int,
        nodes_ks: list[int],
    ) -> tuple[tuple[float, float], tuple[float, float]]:
        """Evaluate base via `evaluate_spec` and then tree variant via `evaluate_tree_fast` (~20ms!)."""
        hit0 = eval_cache.get(base_key)
        hit1 = eval_cache.get(ks_key)
        if hit0 is not None and hit1 is not None:
            return hit0, hit1
        r0 = worker.evaluate_spec(spec_base)
        v0 = (float(r0.stats.effective_dps) if r0.ok else 0.0, float(r0.stats.total_ehp) if r0.ok else 0.0)
        eval_cache[base_key] = v0
        r1 = worker.evaluate_tree_fast(cls_id, asc_id, nodes_ks)
        v1 = (float(r1.stats.effective_dps) if r1.ok else 0.0, float(r1.stats.total_ehp) if r1.ok else 0.0)
        eval_cache[ks_key] = v1
        return v0, v1

    findings: list[dict[str, Any]] = []

    for p in probes:
        ckey_str = p["context_key"]
        ctx = contexts.get(ckey_str)
        if ctx is None:
            continue

        family = p["family"]
        cls_id = int(p["class_id"])
        asc_id = int(p["ascendancy_id"])
        start_nid = int(p["start_node_id"])
        base_items = ctx["items"]
        main_group = ctx["main_group"]
        tags_set = set(p.get("tags") or [])
        check_ailments = bool(tags_set & {"ailment_scale", "ele_convert"})

        base_attr_line = (
            "+550 to Strength\n+180 to Dexterity\n+180 to Intelligence"
            if p.get("giants_blood_shield")
            else "+180 to all Attributes"
        )
        # Context-aware enabling harness lines (shared identically across f(0), f(A), f(B), f(A+B)
        # so conditional uniques like Crown of Eyes, Blood Barbs, Plaguefinger, and Painter's Servant
        # reveal real superadditivity without ever inflating single-piece baselines!)
        harness_lines: list[str] = [base_attr_line]
        harness_cfg: dict[str, Any] = {}
        if "spell_to_attack" in tags_set:
            harness_lines.append("160% increased Spell Damage")
        if "bleed" in tags_set:
            harness_lines.append("50% chance to inflict Bleeding on Hit")
        if "poison" in tags_set:
            harness_lines.append("50% chance to Poison on Hit")
        if "low_life" in tags_set and family in ("unique_unique", "unique_keystone"):
            harness_cfg["conditionLowLife"] = True
        base_attr_line = "\n".join(harness_lines)

        def _make_spec(
            items: list[dict[str, str]],
            nodes: list[int],
            skills: list[dict[str, Any]] | None = None,
            extra_cfg: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            cfg = dict(HONEST_BOSS_CONFIG)
            if harness_cfg:
                cfg.update(harness_cfg)
            if extra_cfg:
                cfg.update(extra_cfg)
            return {
                "level": 95,
                "classId": cls_id,
                "ascendancyId": asc_id,
                "nodes": nodes,
                "items": items,
                "skills": skills or [main_group],
                "mainSocketGroup": 1,
                "config": cfg,
                "includeExports": False,
            }

        # --------------------------------------------------------------
        # 1. Stat-Stacker Probe
        # --------------------------------------------------------------
        if family == "stat_stacker":
            axis = str(p["stat_axis"])
            synth_mod, _ = _STAT_AXIS_SYNTHETIC_MODS[axis]
            piece_kind = p["piece_kind"]
            piece_name = p["piece_name"]
            nodes = [start_nid]

            items_00 = _inject_screening_mod(base_items, base_attr_line)
            items_0S = _inject_screening_mod(items_00, synth_mod)

            if piece_kind == "unique":
                slot = p["piece_slot"]
                raw_u = format_unique_for_pob(p["piece_raw"], slot=slot, tier_name=tier_name)
                items_P0 = _inject_screening_mod(_replace_item_slot(base_items, slot, raw_u), base_attr_line, avoid_slots=(slot,))
                items_PS = _inject_screening_mod(items_P0, synth_mod, avoid_slots=(slot,))
                skills_0 = [main_group]
                skills_P = [main_group]
            else:
                sp_id = spirit_gem_ids.get(piece_name, "")
                if not sp_id:
                    continue
                items_P0 = items_00
                items_PS = items_0S
                skills_0 = [main_group]
                skills_P = [
                    main_group,
                    {"label": piece_name, "enabled": True, "gems": [{"id": sp_id, "name": piece_name, "level": 20, "quality": 20}]},
                ]

            d00, e00 = _eval_cached(("st00", ckey_str, base_attr_line), _make_spec(items_00, nodes, skills_0))
            d0S, e0S = _eval_cached(("st0S", ckey_str, base_attr_line, axis), _make_spec(items_0S, nodes, skills_0))
            dP0, eP0 = _eval_cached(("stP0", ckey_str, piece_name), _make_spec(items_P0, nodes, skills_P))
            dPS, ePS = _eval_cached(("stPS", ckey_str, piece_name, axis), _make_spec(items_PS, nodes, skills_P))

            if dP0 <= 0.0 or d00 <= 0.0:
                continue

            ratio_piece_dps = dPS / max(1.0, dP0)
            ratio_base_dps = d0S / max(1.0, d00)
            stack_lift_dps = ratio_piece_dps / max(1.0, ratio_base_dps)

            ratio_piece_ehp = ePS / max(1.0, eP0)
            ratio_base_ehp = e0S / max(1.0, e00)
            stack_lift_ehp = ratio_piece_ehp / max(1.0, ratio_base_ehp)

            off_ok = (
                stack_lift_dps >= min_synergy
                and ratio_piece_dps >= 1.15
                and dPS >= 5000.0
                and dPS >= 0.20 * d00
            )
            def_ok = (
                stack_lift_ehp >= min_synergy
                and (ePS / max(1.0, e0S, eP0)) >= 1.25
                and dPS >= 0.75 * d00
                and dPS >= 5000.0
            )
            if off_ok or def_ok:
                syn_val = stack_lift_dps if off_ok else stack_lift_ehp
                dps_lift = ratio_piece_dps if off_ok else (dPS / max(1.0, d00))
                ehp_lift = ePS / max(1.0, e00, eP0, e0S)
                findings.append({
                    "probe": p,
                    "synergy_ratio": syn_val,
                    "dps_lift": dps_lift,
                    "ehp_lift": ehp_lift,
                    "baseline_dps": dP0 if off_ok else d00,
                    "combo_dps": dPS,
                    "mode": "offense" if off_ok else "defense",
                })
            continue

        # --------------------------------------------------------------
        # 2. Unique + Keystone (or Spirit Buff + Keystone)
        # --------------------------------------------------------------
        if family == "unique_keystone":
            path = [int(n) for n in p["keystone_path"]]
            nodes_no_ks = path[:-1] if len(path) > 1 else [start_nid]
            nodes_ks = path
            kname = p["keystone_name"]
            is_hp = bool(p.get("hollow_palm", False))
            is_gb = bool(p.get("giants_blood_shield", False))

            if p.get("subkind") == "spirit_keystone":
                sp_name = p["spirit_name"]
                sp_id = spirit_gem_ids.get(sp_name, "")
                if not sp_id:
                    continue
                items_0 = _inject_screening_mod(base_items, base_attr_line)
                sk_0 = [main_group]
                sk_A = [main_group, {"label": sp_name, "enabled": True, "gems": [{"id": sp_id, "name": sp_name, "level": 20, "quality": 20}]}]
                (d0, e0), (dB, eB) = _eval_pair_tree_fast(
                    ("sk0", ckey_str, kname), ("skB", ckey_str, kname),
                    _make_spec(items_0, nodes_no_ks, sk_0), cls_id, asc_id, nodes_ks,
                )
                (dA, eA), (dAB, eAB) = _eval_pair_tree_fast(
                    ("skA", ckey_str, kname, sp_name), ("skAB", ckey_str, kname, sp_name),
                    _make_spec(items_0, nodes_no_ks, sk_A), cls_id, asc_id, nodes_ks,
                )
            else:
                uname = p["unique_name"]
                uslot = p["unique_slot"]
                raw_u = format_unique_for_pob(p["unique_raw"], slot=uslot, tier_name=tier_name)
                items_0 = _inject_screening_mod(base_items, base_attr_line)
                items_A = _inject_screening_mod(_replace_item_slot(base_items, uslot, raw_u), base_attr_line, avoid_slots=(uslot,))

                if is_hp or is_gb or check_ailments:
                    items_B = _drop_item_slots(items_0, ("Weapon 1", "Weapon 2")) if is_hp else items_0
                    items_AB = _drop_item_slots(items_A, ("Weapon 1", "Weapon 2")) if is_hp else items_A
                    d0, e0 = _eval_cached(("uk0", ckey_str, kname), _make_spec(items_0, nodes_no_ks), check_ailments)
                    dB, eB = _eval_cached(("ukB", ckey_str, kname), _make_spec(items_B, nodes_ks), check_ailments)
                    dA, eA = _eval_cached(("ukA", ckey_str, kname, uname), _make_spec(items_A, nodes_no_ks), check_ailments)
                    dAB, eAB = _eval_cached(("ukAB", ckey_str, kname, uname), _make_spec(items_AB, nodes_ks), check_ailments)
                else:
                    (d0, e0), (dB, eB) = _eval_pair_tree_fast(
                        ("uk0", ckey_str, kname), ("ukB", ckey_str, kname),
                        _make_spec(items_0, nodes_no_ks), cls_id, asc_id, nodes_ks,
                    )
                    (dA, eA), (dAB, eAB) = _eval_pair_tree_fast(
                        ("ukA", ckey_str, kname, uname), ("ukAB", ckey_str, kname, uname),
                        _make_spec(items_A, nodes_no_ks), cls_id, asc_id, nodes_ks,
                    )

            if d0 <= 0.0 or dA <= 0.0 or dB <= 0.0:
                continue

            syn_dps = (dAB * d0) / max(1.0, dA * dB)
            dps_lift = dAB / max(1.0, d0, dA, dB)
            syn_ehp = (eAB * e0) / max(1.0, eA * eB) if (e0 > 0 and eA > 0 and eB > 0) else 1.0
            ehp_lift = eAB / max(1.0, e0, eA, eB) if max(e0, eA, eB) > 0 else 1.0

            off_ok = (
                (syn_dps >= min_synergy and dps_lift >= 1.12 and dAB >= 5000.0)
                or (
                    syn_dps >= max(1.22, min_synergy)
                    and dAB >= 1.15 * dA
                    and dAB >= 1.15 * dB
                    and dAB >= 5000.0
                )
            )
            def_ok = syn_ehp >= min_synergy and ehp_lift >= 1.30 and dAB >= 0.75 * d0 and dAB >= 5000.0
            if off_ok or def_ok:
                findings.append({
                    "probe": p,
                    "synergy_ratio": syn_dps if off_ok else syn_ehp,
                    "dps_lift": dps_lift,
                    "ehp_lift": ehp_lift,
                    "baseline_dps": d0,
                    "combo_dps": dAB,
                    "mode": "offense" if off_ok else "defense",
                })
            continue

        # --------------------------------------------------------------
        # 3. Pairwise Unique + Unique
        # --------------------------------------------------------------
        if family == "unique_unique":
            ua_name, ua_slot = p["unique_a_name"], p["unique_a_slot"]
            ub_name, ub_slot = p["unique_b_name"], p["unique_b_slot"]
            raw_a = format_unique_for_pob(p["unique_a_raw"], slot=ua_slot, tier_name=tier_name)
            raw_b = format_unique_for_pob(p["unique_b_raw"], slot=ub_slot, tier_name=tier_name)
            nodes = [start_nid]

            items_0 = _inject_screening_mod(base_items, base_attr_line)
            items_A = _inject_screening_mod(_replace_item_slot(base_items, ua_slot, raw_a), base_attr_line, avoid_slots=(ua_slot,))
            items_B = _inject_screening_mod(_replace_item_slot(base_items, ub_slot, raw_b), base_attr_line, avoid_slots=(ub_slot,))
            items_AB = _inject_screening_mod(
                _replace_item_slot(_replace_item_slot(base_items, ua_slot, raw_a), ub_slot, raw_b),
                base_attr_line,
                avoid_slots=(ua_slot, ub_slot),
            )

            d0, e0 = _eval_cached(("uu0", ckey_str, check_ailments), _make_spec(items_0, nodes), check_ailments)
            dA, eA = _eval_cached(("uuA", ckey_str, ua_name, ua_slot, check_ailments), _make_spec(items_A, nodes), check_ailments)
            dB, eB = _eval_cached(("uuB", ckey_str, ub_name, ub_slot, check_ailments), _make_spec(items_B, nodes), check_ailments)
            dAB, eAB = _eval_cached(("uuAB", ckey_str, ua_name, ub_name, check_ailments), _make_spec(items_AB, nodes), check_ailments)

            if d0 <= 0.0 or dA <= 0.0 or dB <= 0.0:
                continue

            syn_dps = (dAB * d0) / max(1.0, dA * dB)
            dps_lift = dAB / max(1.0, d0, dA, dB)
            syn_ehp = (eAB * e0) / max(1.0, eA * eB) if (e0 > 0 and eA > 0 and eB > 0) else 1.0
            ehp_lift = eAB / max(1.0, e0, eA, eB) if max(e0, eA, eB) > 0 else 1.0

            off_ok = (
                (syn_dps >= min_synergy and dps_lift >= 1.12 and dAB >= 5000.0)
                or (
                    syn_dps >= max(1.22, min_synergy)
                    and dAB >= 1.15 * dA
                    and dAB >= 1.15 * dB
                    and dAB >= 5000.0
                )
            )
            def_ok = syn_ehp >= min_synergy and ehp_lift >= 1.30 and dAB >= 0.75 * d0 and dAB >= 5000.0
            if off_ok or def_ok:
                findings.append({
                    "probe": p,
                    "synergy_ratio": syn_dps if off_ok else syn_ehp,
                    "dps_lift": dps_lift,
                    "ehp_lift": ehp_lift,
                    "baseline_dps": d0,
                    "combo_dps": dAB,
                    "mode": "offense" if off_ok else "defense",
                })
            continue

        # --------------------------------------------------------------
        # 4. Unique + Ascendancy Notable
        # --------------------------------------------------------------
        if family == "unique_ascendancy":
            uname, uslot = p["unique_name"], p["unique_slot"]
            nname = p["notable_name"]
            npath = [int(n) for n in p["notable_path"]]
            raw_u = format_unique_for_pob(p["unique_raw"], slot=uslot, tier_name=tier_name)
            nodes_0 = [start_nid]
            nodes_asc = [start_nid, *npath]

            items_0 = _inject_screening_mod(base_items, base_attr_line)
            items_A = _inject_screening_mod(_replace_item_slot(base_items, uslot, raw_u), base_attr_line, avoid_slots=(uslot,))

            if check_ailments:
                d0, e0 = _eval_cached(("ua0", ckey_str, True), _make_spec(items_0, nodes_0), True)
                dA, eA = _eval_cached(("uaA", ckey_str, uname, True), _make_spec(items_A, nodes_0), True)
                dB, eB = _eval_cached(("uaB", ckey_str, nname, True), _make_spec(items_0, nodes_asc), True)
                dAB, eAB = _eval_cached(("uaAB", ckey_str, uname, nname, True), _make_spec(items_A, nodes_asc), True)
            else:
                (d0, e0), (dB, eB) = _eval_pair_tree_fast(
                    ("ua0", ckey_str, False), ("uaB", ckey_str, nname, False),
                    _make_spec(items_0, nodes_0), cls_id, asc_id, nodes_asc,
                )
                (dA, eA), (dAB, eAB) = _eval_pair_tree_fast(
                    ("uaA", ckey_str, uname, False), ("uaAB", ckey_str, uname, nname, False),
                    _make_spec(items_A, nodes_0), cls_id, asc_id, nodes_asc,
                )

            if d0 <= 0.0 or dA <= 0.0 or dB <= 0.0:
                continue

            syn_dps = (dAB * d0) / max(1.0, dA * dB)
            dps_lift = dAB / max(1.0, d0, dA, dB)
            syn_ehp = (eAB * e0) / max(1.0, eA * eB) if (e0 > 0 and eA > 0 and eB > 0) else 1.0
            ehp_lift = eAB / max(1.0, e0, eA, eB) if max(e0, eA, eB) > 0 else 1.0

            off_ok = (
                (syn_dps >= min_synergy and dps_lift >= 1.12 and dAB >= 5000.0)
                or (
                    syn_dps >= max(1.22, min_synergy)
                    and dAB >= 1.15 * dA
                    and dAB >= 1.15 * dB
                    and dAB >= 5000.0
                )
            )
            def_ok = syn_ehp >= min_synergy and ehp_lift >= 1.30 and dAB >= 0.75 * d0 and dAB >= 5000.0
            if off_ok or def_ok:
                findings.append({
                    "probe": p,
                    "synergy_ratio": syn_dps if off_ok else syn_ehp,
                    "dps_lift": dps_lift,
                    "ehp_lift": ehp_lift,
                    "baseline_dps": d0,
                    "combo_dps": dAB,
                    "mode": "offense" if off_ok else "defense",
                })
            continue

        # --------------------------------------------------------------
        # 5. Unique + Lineage / Build-Defining Support
        # --------------------------------------------------------------
        if family == "unique_support":
            uname, uslot = p["unique_name"], p["unique_slot"]
            sname, sid = p["support_name"], p["support_id"]
            raw_u = format_unique_for_pob(p["unique_raw"], slot=uslot, tier_name=tier_name)
            nodes = [start_nid]

            items_0 = _inject_screening_mod(base_items, base_attr_line)
            items_A = _inject_screening_mod(_replace_item_slot(base_items, uslot, raw_u), base_attr_line, avoid_slots=(uslot,))

            sup_group = dict(main_group)
            sup_gems = list(main_group["gems"])
            if not any(g.get("name", "").lower() == sname.lower() for g in sup_gems):
                sup_gems.append({"id": sid, "name": sname, "level": 1, "quality": 0})
            sup_group["gems"] = sup_gems

            d0, e0 = _eval_cached(("us0", ckey_str, check_ailments), _make_spec(items_0, nodes, [main_group]), check_ailments)
            dB, eB = _eval_cached(("usB", ckey_str, sname, check_ailments), _make_spec(items_0, nodes, [sup_group]), check_ailments)
            dA, eA = _eval_cached(("usA", ckey_str, uname, check_ailments), _make_spec(items_A, nodes, [main_group]), check_ailments)
            dAB, eAB = _eval_cached(("usAB", ckey_str, uname, sname, check_ailments), _make_spec(items_A, nodes, [sup_group]), check_ailments)

            if d0 <= 0.0 or dA <= 0.0 or dB <= 0.0:
                continue

            syn_dps = (dAB * d0) / max(1.0, dA * dB)
            dps_lift = dAB / max(1.0, d0, dA, dB)
            syn_ehp = (eAB * e0) / max(1.0, eA * eB) if (e0 > 0 and eA > 0 and eB > 0) else 1.0
            ehp_lift = eAB / max(1.0, e0, eA, eB) if max(e0, eA, eB) > 0 else 1.0

            off_ok = (
                (syn_dps >= min_synergy and dps_lift >= 1.12 and dAB >= 5000.0)
                or (
                    syn_dps >= max(1.22, min_synergy)
                    and dAB >= 1.15 * dA
                    and dAB >= 1.15 * dB
                    and dAB >= 5000.0
                )
            )
            def_ok = syn_ehp >= min_synergy and ehp_lift >= 1.30 and dAB >= 0.75 * d0 and dAB >= 5000.0
            if off_ok or def_ok:
                findings.append({
                    "probe": p,
                    "synergy_ratio": syn_dps if off_ok else syn_ehp,
                    "dps_lift": dps_lift,
                    "ehp_lift": ehp_lift,
                    "baseline_dps": d0,
                    "combo_dps": dAB,
                    "mode": "offense" if off_ok else "defense",
                })
            continue

        # --------------------------------------------------------------
        # 6. Energy Meta Chain (Driver -> Energy Meta Host -> Triggerable Spell)
        # --------------------------------------------------------------
        if family == "energy_meta_chain":
            from poe2_engine.rotation_optimizer import mana_sustainability_factor
            from poe2_engine.spark_hits import paid_spark_multiplier

            host_name = str(p["trigger_host"])
            host_id = str(p["trigger_host_id"])
            payload_name = str(p["trigger_payload"])
            payload_id = str(p["trigger_payload_id"])
            driver_name = str(p["skill_name"])
            nodes = [start_nid]

            # Shared endgame-caster screening harness (identical across driver & joint; NEVER exported)
            # so a bare 1-node screening skeleton reaches realistic boss ailment/crit Energy rates.
            em_harness = (
                f"{base_attr_line}\n+120 to Spirit\n"
                "180% increased Spell Damage\n"
                "200% increased Chance to Shock\n"
                "200% increased Chance to Ignite\n"
                "200% increased Freeze Buildup\n"
                "200% increased Critical Hit Chance for Spells\n"
                "150% increased Mana Regeneration Rate"
            )
            items_em = _inject_screening_mod(base_items, em_harness)
            driver_group = dict(main_group)
            if host_name != "Cast on Critical":
                driver_group["gems"] = [
                    g for g in (main_group.get("gems") or ())
                    if str(g.get("name", "")).lower() not in energy_trigger.NO_AILMENTS
                ]
            pl_sups = list(p.get("payload_supports") or [])
            hosted_group = {
                "label": f"{energy_trigger.LABEL}{payload_name} by {host_name})",
                "enabled": True,
                "includeInFullDPS": False,
                "mainActiveSkill": 2,
                "pinMainActiveSkill": True,
                "set1": True,
                "set2": True,
                "gems": [
                    {"id": host_id, "name": host_name, "level": 20, "quality": 20},
                    {"id": payload_id, "name": payload_name, "level": 20, "quality": 20},
                    *pl_sups,
                ],
            }
            spec_drv = dict(_make_spec(items_em, nodes, [driver_group]), includeGroupWitness=True)
            spec_jnt = dict(_make_spec(items_em, nodes, [driver_group, hosted_group]), includeGroupWitness=True)
            ev_drv = worker.evaluate_spec(spec_drv)
            ev_jnt = worker.evaluate_spec(spec_jnt)
            if not ev_drv.ok or not ev_jnt.ok or ev_jnt.stats.spirit_unreserved < 0:
                continue

            d_drv_raw = float(ev_drv.stats.effective_dps)
            if d_drv_raw <= 0.0 or ev_drv.stats.speed <= 0.0:
                continue
            drv_spark_mult = float(
                paid_spark_multiplier(
                    driver_name,
                    ev_drv.stats.skill_duration,
                    ev_drv.stats.projectile_speed_mod,
                    ev_drv.stats.projectile_count,
                )
            )
            drv_sust = (d_drv_raw * drv_spark_mult) * mana_sustainability_factor(
                ev_drv.stats.mana_cost, ev_drv.stats.speed, ev_drv.stats
            )[0]

            trig_w = next(
                (
                    w for w in ev_jnt.group_witnesses
                    if w.gem_name == host_name and w.trigger_rate > 0 and w.average_damage > 0
                ),
                None,
            )
            if trig_w is None:
                continue
            # Verified Tier-1 hosts check open_rule; Tier-2 experimental probes keep rule_tier=2 (never official)
            if int(p.get("rule_tier", 1)) == 1 and not energy_trigger.open_rule(host_name, payload_name):
                continue
            spark_mult = float(
                paid_spark_multiplier(
                    driver_name,
                    ev_jnt.stats.skill_duration,
                    ev_jnt.stats.projectile_speed_mod,
                    ev_jnt.stats.projectile_count,
                    action=f"{host_name}->{payload_name}",
                )
            )
            rate = float(trig_w.trigger_rate) * spark_mult
            if trig_w.cooldown > 0:
                rate = min(rate, 1.0 / float(trig_w.cooldown))
            jnt_dps = float(ev_jnt.stats.effective_dps) * spark_mult + float(trig_w.average_damage) * rate
            eff_mana_cost = float(ev_jnt.stats.mana_cost) + (float(trig_w.mana_cost) * rate / max(1e-6, float(ev_jnt.stats.speed)))
            jnt_sust = jnt_dps * mana_sustainability_factor(eff_mana_cost, ev_jnt.stats.speed, ev_jnt.stats)[0]

            dps_lift = jnt_sust / max(1.0, drv_sust)
            if dps_lift >= min_synergy and jnt_sust >= 5000.0:
                findings.append({
                    "probe": p,
                    "synergy_ratio": dps_lift,
                    "dps_lift": dps_lift,
                    "ehp_lift": float(ev_jnt.stats.total_ehp) / max(1.0, float(ev_drv.stats.total_ehp)),
                    "baseline_dps": drv_sust,
                    "combo_dps": jnt_sust,
                    "mode": "offense",
                })
            continue

        # --------------------------------------------------------------
        # 7. Damage Conversion & Cross-Ailment Chain
        # --------------------------------------------------------------
        if family == "conversion_chain":
            target_elem = str(p.get("target_element") or "").lower()
            target_name_low = str(p.get("target_name") or "").lower()
            scale_mod_map = {
                "chaos": "150% increased Chaos Damage",
                "cold": "150% increased Cold Damage",
                "fire": "150% increased Fire Damage",
                "lightning": "150% increased Lightning Damage",
                "poison": "150% increased Chaos Damage\n60% chance to Poison on Hit",
                "ignite": "150% increased Magnitude of Ignite you inflict",
                "chaos_ignite": "150% increased Chaos Damage\n100% increased Magnitude of Ignite you inflict",
                "bleeding": "150% increased Magnitude of Bleeding you inflict\n60% chance to inflict Bleeding on Hit",
                "shock": "150% increased Magnitude of Shock you inflict",
                "freeze": "150% increased Cold Damage",
                "chill": "150% increased Cold Damage",
            }
            scale_mod = scale_mod_map.get(target_name_low) or scale_mod_map.get(target_elem) or "150% increased Elemental Damage"

            if p.get("subkind") == "keystone_conversion":
                path = [int(n) for n in p["keystone_path"]]
                nodes_0 = path[:-1] if len(path) > 1 else [start_nid]
                nodes_A = path
                items_0 = _inject_screening_mod(base_items, base_attr_line)
                items_B = _inject_screening_mod(items_0, scale_mod)
                d0, e0 = _eval_cached(("cvk0", ckey_str, p["keystone_name"]), _make_spec(items_0, nodes_0), True)
                dA, eA = _eval_cached(("cvkA", ckey_str, p["keystone_name"]), _make_spec(items_0, nodes_A), True)
                dB, eB = _eval_cached(("cvkB", ckey_str, p["keystone_name"], scale_mod), _make_spec(items_B, nodes_0), True)
                dAB, eAB = _eval_cached(("cvkAB", ckey_str, p["keystone_name"], scale_mod), _make_spec(items_B, nodes_A), True)
            else:
                uname, uslot = p["unique_name"], p["unique_slot"]
                raw_u = format_unique_for_pob(p["unique_raw"], slot=uslot, tier_name=tier_name)
                nodes_0 = [start_nid]
                items_0 = _inject_screening_mod(base_items, base_attr_line)
                items_B = _inject_screening_mod(items_0, scale_mod)
                items_A = _inject_screening_mod(_replace_item_slot(base_items, uslot, raw_u), base_attr_line, avoid_slots=(uslot,))
                items_AB = _inject_screening_mod(items_A, scale_mod, avoid_slots=(uslot,))
                d0, e0 = _eval_cached(("cvu0", ckey_str, scale_mod), _make_spec(items_0, nodes_0), True)
                dA, eA = _eval_cached(("cvuA", ckey_str, uname), _make_spec(items_A, nodes_0), True)
                dB, eB = _eval_cached(("cvuB", ckey_str, scale_mod), _make_spec(items_B, nodes_0), True)
                dAB, eAB = _eval_cached(("cvuAB", ckey_str, uname, scale_mod), _make_spec(items_AB, nodes_0), True)

            if d0 <= 0.0 or dA <= 0.0 or dB <= 0.0:
                continue
            syn_dps = (dAB * d0) / max(1.0, dA * dB)
            dps_lift = dAB / max(1.0, d0, dA, dB)
            ehp_lift = eAB / max(1.0, e0, eA, eB) if max(e0, eA, eB) > 0 else 1.0
            if syn_dps >= min_synergy and dAB >= 1.12 * dA and dAB >= 5000.0:
                findings.append({
                    "probe": p,
                    "synergy_ratio": syn_dps,
                    "dps_lift": dps_lift,
                    "ehp_lift": ehp_lift,
                    "baseline_dps": d0,
                    "combo_dps": dAB,
                    "mode": "offense",
                })
            continue

        # --------------------------------------------------------------
        # 8. Skill-Granting Supports, Ascendancy Notables & Uniques
        # --------------------------------------------------------------
        if family == "skill_granting":
            subkind = str(p.get("subkind") or "")
            items_0 = _inject_screening_mod(base_items, base_attr_line)
            if subkind == "skill_granting_support":
                sname, sid = p["support_name"], p["support_id"]
                nodes = [start_nid]
                sup_group = dict(main_group)
                sup_gems = list(main_group["gems"])
                if not any(g.get("name", "").lower() == sname.lower() for g in sup_gems):
                    sup_gems.append({"id": sid, "name": sname, "level": 1, "quality": 0})
                sup_group["gems"] = sup_gems
                d0, e0 = _eval_cached(("sgs0", ckey_str), _make_spec(items_0, nodes, [main_group]))
                d1, e1 = _eval_cached(("sgs1", ckey_str, sname), _make_spec(items_0, nodes, [sup_group]))
                if d1 >= 5000.0 and (d0 <= 0.0 or d1 / max(1.0, d0) >= min_synergy):
                    lift = (d1 / max(1.0, d0)) if d0 > 0.0 else min(5.0, max(min_synergy, d1 / 10000.0))
                    findings.append({
                        "probe": p,
                        "synergy_ratio": lift,
                        "dps_lift": lift,
                        "ehp_lift": e1 / max(1.0, e0),
                        "baseline_dps": d0,
                        "combo_dps": d1,
                        "mode": "offense",
                    })
            elif subkind == "skill_granting_ascendancy":
                nname = p["notable_name"]
                npath = [int(n) for n in p["notable_path"]]
                (d0, e0), (d1, e1) = _eval_pair_tree_fast(
                    ("sga0", ckey_str),
                    ("sga1", ckey_str, nname),
                    _make_spec(items_0, [start_nid]),
                    cls_id,
                    asc_id,
                    [start_nid, *npath],
                )
                if d1 >= 5000.0 and d0 > 0.0 and (d1 / d0) >= min_synergy:
                    lift = d1 / d0
                    findings.append({
                        "probe": p,
                        "synergy_ratio": lift,
                        "dps_lift": lift,
                        "ehp_lift": e1 / max(1.0, e0),
                        "baseline_dps": d0,
                        "combo_dps": d1,
                        "mode": "offense",
                    })
            elif subkind == "skill_granting_item":
                uname, uslot = p["unique_name"], p["unique_slot"]
                raw_u = format_unique_for_pob(p["unique_raw"], slot=uslot, tier_name=tier_name)
                items_1 = _inject_screening_mod(_replace_item_slot(base_items, uslot, raw_u), base_attr_line, avoid_slots=(uslot,))
                nodes = [start_nid]
                d0, e0 = _eval_cached(("sgi0", ckey_str), _make_spec(items_0, nodes))
                d1, e1 = _eval_cached(("sgi1", ckey_str, uname), _make_spec(items_1, nodes))
                if d1 >= 5000.0 and d0 > 0.0 and (d1 / d0) >= min_synergy:
                    lift = d1 / d0
                    findings.append({
                        "probe": p,
                        "synergy_ratio": lift,
                        "dps_lift": lift,
                        "ehp_lift": e1 / max(1.0, e0),
                        "baseline_dps": d0,
                        "combo_dps": d1,
                        "mode": "offense",
                    })

    return findings


def _finding_to_blueprint(
    game_data: GameData,
    finding: dict[str, Any],
) -> ComboBlueprint:
    """Convert a verified Stage 2 black-box finding into a clean `ComboBlueprint`."""
    p = finding["probe"]
    family = p["family"]
    asc_name = str(p["ascendancy_name"])
    cls_name = str(p["class_name"])
    sk_name = str(p["skill_name"])
    gem = game_data.active_gems_by_name.get(sk_name) or game_data.gems_by_name.get(sk_name)
    tags = set(p.get("tags") or [])

    locked_uniques: list[str] = []
    locked_keystones: list[str] = []
    locked_supports: list[str] = []
    stat_axis = ""
    empty_offhand = bool(p.get("empty_offhand", False))
    giants_blood_shield = bool(p.get("giants_blood_shield", False))
    trigger_host = str(p.get("trigger_host", "") or "")
    trigger_payload = str(p.get("trigger_payload", "") or "")
    required_ascendancy_notable = str(p.get("required_ascendancy_notable", "") or "")
    rule_ids = [str(r) for r in (p.get("rule_ids") or []) if str(r).strip()]
    rule_tier = int(p.get("rule_tier", 1) or 1)
    pieces: list[str] = []
    label = ""
    slug_parts: list[str] = []

    syn = float(finding["synergy_ratio"])
    dps_lift = float(finding["dps_lift"])
    ehp_lift = float(finding["ehp_lift"])
    base_dps = float(finding["baseline_dps"])
    combo_dps = float(finding["combo_dps"])
    mode = str(finding.get("mode", "offense"))

    if family == "stat_stacker":
        stat_axis = str(p["stat_axis"])
        _, axis_label = _STAT_AXIS_SYNTHETIC_MODS[stat_axis]
        pname = str(p["piece_name"])
        if p["piece_kind"] == "unique":
            locked_uniques.append(pname)
        pieces = [pname, axis_label, asc_name]
        label = f"{pname} + {axis_label}"
        slug_parts = [pname, stat_axis]
        if mode == "defense":
            summary = (
                f"Black-box PoB2 probing measured {syn:.2f}x {axis_label} EHP superadditivity "
                f"with {pname} on {asc_name} {sk_name} ({ehp_lift:.2f}x EHP lift)."
            )
        else:
            summary = (
                f"Black-box PoB2 probing measured {syn:.2f}x {axis_label} multiplicative DPS scaling "
                f"with {pname} on {asc_name} {sk_name} ({dps_lift:.2f}x stat-stack lift)."
            )
    elif family == "unique_keystone":
        kname = str(p["keystone_name"])
        locked_keystones.append(kname)
        if p.get("subkind") == "spirit_keystone":
            sp_name = str(p["spirit_name"])
            pieces = [sp_name, f"{kname} (Keystone)"]
            label = f"{sp_name} + {kname}"
            slug_parts = [sp_name, kname]
            partner = sp_name
        else:
            uname = str(p["unique_name"])
            locked_uniques.append(uname)
            pieces = [uname, f"{kname} (Keystone)"]
            label = f"{uname} + {kname}"
            slug_parts = [uname, kname]
            partner = uname
        if mode == "defense":
            summary = (
                f"{partner} + {kname} delivered {syn:.2f}x EHP superadditivity "
                f"({ehp_lift:.2f}x EHP lift while retaining {dps_lift:.2f}x DPS) on {asc_name} {sk_name}."
            )
        else:
            summary = (
                f"{partner} + {kname} delivered {syn:.2f}x superadditive DPS synergy "
                f"({dps_lift:.2f}x DPS lift) on {asc_name} {sk_name}."
            )
    elif family == "unique_unique":
        ua = str(p["unique_a_name"])
        ub = str(p["unique_b_name"])
        locked_uniques = [ua, ub]
        pieces = [ua, ub]
        label = f"{ua} + {ub}"
        slug_parts = [ua, ub]
        if mode == "defense":
            summary = (
                f"{ua} + {ub} achieved {syn:.2f}x EHP superadditivity "
                f"({ehp_lift:.2f}x EHP lift) on {asc_name} {sk_name}."
            )
        else:
            summary = (
                f"{ua} + {ub} achieved {syn:.2f}x superadditive DPS synergy "
                f"({dps_lift:.2f}x DPS lift) on {asc_name} {sk_name}."
            )
    elif family == "unique_ascendancy":
        uname = str(p["unique_name"])
        nname = str(p["notable_name"])
        locked_uniques = [uname]
        required_ascendancy_notable = nname
        pieces = [uname, f"{asc_name}: {nname}"]
        label = f"{uname} + {nname}"
        slug_parts = [uname, nname]
        if mode == "defense":
            summary = (
                f"{uname} + {asc_name}'s {nname} achieved {syn:.2f}x EHP superadditivity "
                f"({ehp_lift:.2f}x EHP lift) on {sk_name}."
            )
        else:
            summary = (
                f"{uname} + {asc_name}'s {nname} achieved {syn:.2f}x superadditive DPS synergy "
                f"({dps_lift:.2f}x DPS lift) on {sk_name}."
            )
    elif family == "energy_meta_chain":
        pieces = [sk_name, trigger_host, trigger_payload]
        label = f"{trigger_host} + {trigger_payload}"
        slug_parts = [trigger_host, trigger_payload]
        summary = (
            f"{sk_name} driving {trigger_host} -> {trigger_payload} delivered {dps_lift:.2f}x "
            f"Mana-sustained joint DPS lift on {asc_name}."
        )
    elif family == "conversion_chain":
        tname = str(p.get("target_name") or p.get("target_element") or "ailment")
        if p.get("subkind") == "keystone_conversion":
            kname = str(p["keystone_name"])
            locked_keystones = [kname]
            pieces = [kname, tname]
            label = f"{kname} -> {tname}"
            slug_parts = [kname, tname]
            src_label = kname
        else:
            uname = str(p["unique_name"])
            locked_uniques = [uname]
            pieces = [uname, tname]
            label = f"{uname} -> {tname}"
            slug_parts = [uname, tname]
            src_label = uname
        summary = (
            f"{src_label} conversion/ailment unlock ({tname}) measured {syn:.2f}x superadditive "
            f"DPS scaling ({dps_lift:.2f}x lift) on {asc_name} {sk_name}."
        )
    elif family == "skill_granting":
        subkind = str(p.get("subkind") or "")
        granted = str(p.get("granted_skill") or "")
        if subkind == "skill_granting_support":
            sname = str(p["support_name"])
            locked_supports = [sname]
            pieces = [sname, granted] if granted else [sname]
            label = f"{sname} ({granted})" if granted else sname
            slug_parts = [sname, granted or "support"]
        elif subkind == "skill_granting_ascendancy":
            nname = str(p["notable_name"])
            required_ascendancy_notable = nname
            pieces = [f"{asc_name}: {nname}", granted] if granted else [f"{asc_name}: {nname}"]
            label = f"{nname} ({granted})" if granted else nname
            slug_parts = [nname, granted or "ascendancy"]
        else:
            uname = str(p["unique_name"])
            locked_uniques = [uname]
            pieces = [uname, granted] if granted else [uname]
            label = f"{uname} ({granted})" if granted else uname
            slug_parts = [uname, granted or "item"]
        summary = (
            f"Skill-granting chain {label} delivered {dps_lift:.2f}x DPS lift on {asc_name} {sk_name}."
        )
    else:
        uname = str(p["unique_name"])
        sname = str(p["support_name"])
        locked_uniques = [uname]
        locked_supports = [sname]
        pieces = [uname, f"{sname} (Support)"]
        label = f"{uname} + {sname}"
        slug_parts = [uname, sname]
        summary = (
            f"{uname} + {sname} delivered {syn:.2f}x superadditive DPS synergy "
            f"({dps_lift:.2f}x DPS lift) on {asc_name} {sk_name}."
        )

    off_p, def_p = (
        _infer_profiles_for_blueprint(
            skill=gem,
            class_name=cls_name,
            tags=tags,
            locked_keystones=locked_keystones,
            stat_axis=stat_axis,
            giants_blood_shield=giants_blood_shield,
        )
        if gem is not None
        else ("", "")
    )

    return ComboBlueprint(
        id=_make_combo_id(asc_name, sk_name, slug_parts),
        label=label,
        ascendancy_name=asc_name,
        main_skill=sk_name,
        locked_uniques=locked_uniques,
        locked_keystones=locked_keystones,
        locked_supports=locked_supports,
        stat_axis=stat_axis,
        offense_profile=off_p,
        defense_profile=def_p,
        empty_offhand=empty_offhand,
        giants_blood_shield=giants_blood_shield,
        synergy_ratio=syn,
        dps_lift=dps_lift,
        ehp_lift=ehp_lift,
        baseline_dps=base_dps,
        combo_dps=combo_dps,
        summary=summary,
        pieces=pieces,
        trigger_host=trigger_host,
        trigger_payload=trigger_payload,
        required_ascendancy_notable=required_ascendancy_notable,
        rule_ids=rule_ids,
        rule_tier=rule_tier,
    )


def _deduplicate_and_rank_blueprints(
    blueprints: list[ComboBlueprint],
    top_k: int = 40,
) -> list[ComboBlueprint]:
    """Rank discovered combos by synergy strength while enforcing mechanical & cell diversity."""
    def _rank_key(bp: ComboBlueprint) -> tuple[float, float, str]:
        lift = max(bp.dps_lift, bp.ehp_lift)
        score = bp.synergy_ratio * (0.65 + 0.35 * min(3.0, lift))
        return (-score, -bp.combo_dps, bp.id)

    ranked = sorted(blueprints, key=_rank_key)
    seen_ids: set[str] = set()
    core_counts: dict[tuple[Any, ...], int] = defaultdict(int)
    cell_counts: dict[tuple[str, str], int] = defaultdict(int)
    selected: list[ComboBlueprint] = []

    for bp in ranked:
        if bp.id in seen_ids:
            continue
        core_key = (
            tuple(sorted(u.lower() for u in bp.locked_uniques)),
            tuple(sorted(k.lower() for k in bp.locked_keystones)),
            tuple(sorted(s.lower() for s in bp.locked_supports)),
            bp.stat_axis,
            bp.trigger_host.lower(),
            bp.trigger_payload.lower(),
            bp.required_ascendancy_notable.lower(),
        )
        cell_key = (bp.ascendancy_name.lower(), bp.main_skill.lower())
        if core_counts[core_key] >= 2 or cell_counts[cell_key] >= 2:
            continue
        seen_ids.add(bp.id)
        core_counts[core_key] += 1
        cell_counts[cell_key] += 1
        selected.append(bp)
        if len(selected) >= top_k:
            break

    return selected


# ---------------------------------------------------------------------------
# Public Entrypoint
# ---------------------------------------------------------------------------


def discover_combos(
    game_data: GameData,
    economy: EconomySnapshot | None = None,
    budget_name: str = "endgame",
    workers: int = 16,
    max_probes: int = 1200,
    top_k: int = 40,
    min_synergy: float = 1.18,
    cache_dir: Path = CACHE_DIR,
    progress_cb: Callable[[int, int, str], None] | None = None,
    db_path: DbInput = None,
    include_experimental: bool = False,
) -> list[ComboBlueprint]:
    """Run 2-stage patch-agnostic black-box combo discovery and save top blueprints to cache.

    Stage 1 (<0.5s, 0 PoB2 calls): Mod-graph & SQLite edge candidate generation.
    Stage 2 (~20-90s across workers): Parallel persistent-PoBWorker black-box superadditivity probing.

    Strict registry isolation:
    - Official `discovered_combos.json` NEVER receives `rule_tier != 1` blueprints.
    - When `include_experimental=True`, Tier-2 blueprints are saved separately to
      `discovered_combos_experimental.json`.
    - Tier-3 (`disproved`) blueprints are ALWAYS excluded.
    """
    tier = BUDGET_TIERS.get(budget_name, BUDGET_TIERS["endgame"])
    econ = economy or EconomySnapshot(league="Standard", fetched_at=0.0)
    eff_workers = max(1, min(int(workers), os.cpu_count() or 1))

    if progress_cb:
        progress_cb(0, max(1, max_probes), "Stage 1: Building mod-graph candidate probes...")

    probes = _generate_candidate_probes(
        game_data=game_data,
        economy=econ,
        tier=tier,
        max_probes=max(1, int(max_probes)),
        db_path=db_path,
        include_experimental=include_experimental,
    )
    if not probes:
        save_discovered_combos([], cache_dir=cache_dir)
        if include_experimental:
            save_experimental_combos([], cache_dir=cache_dir)
        return []

    raw_contexts = _build_screening_contexts(game_data, probes, tier)
    contexts_by_str: dict[str, dict[str, Any]] = {}
    valid_probes: list[dict[str, Any]] = []
    for p in probes:
        ckey = (
            str(p["ascendancy_name"]),
            str(p["skill_name"]),
            str(p["weapon_type"]),
            bool(p.get("empty_offhand", False)),
            bool(p.get("giants_blood_shield", False)),
        )
        ctx = raw_contexts.get(ckey)
        if ctx is None:
            continue
        ckey_str = "|".join(str(x) for x in ckey)
        contexts_by_str[ckey_str] = ctx
        p_copy = dict(p)
        p_copy["context_key"] = ckey_str
        valid_probes.append(p_copy)

    if not valid_probes:
        save_discovered_combos([], cache_dir=cache_dir)
        if include_experimental:
            save_experimental_combos([], cache_dir=cache_dir)
        return []

    spirit_gem_ids = {sg.name: sg.id for sg in game_data.spirit_gems}

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in valid_probes:
        grouped[p["context_key"]].append(p)

    target_chunks = max(1, eff_workers * 3)
    chunk_size = max(6, min(20, (len(valid_probes) + target_chunks - 1) // target_chunks))
    chunks: list[list[dict[str, Any]]] = []
    cur_chunk: list[dict[str, Any]] = []
    for plist in grouped.values():
        for p in plist:
            cur_chunk.append(p)
            if len(cur_chunk) >= chunk_size:
                chunks.append(cur_chunk)
                cur_chunk = []
    if cur_chunk:
        chunks.append(cur_chunk)

    chunk_payloads: list[dict[str, Any]] = []
    for ch in chunks:
        needed_ctxs = {p["context_key"]: contexts_by_str[p["context_key"]] for p in ch}
        chunk_payloads.append({
            "probes": ch,
            "contexts": needed_ctxs,
            "tier_name": tier.rare_tier,
            "min_synergy": float(min_synergy),
            "spirit_gem_ids": spirit_gem_ids,
        })

    all_findings: list[dict[str, Any]] = []
    done_probes = 0
    total_probes = len(valid_probes)

    if progress_cb:
        progress_cb(0, total_probes, f"Stage 2: Probing {total_probes} candidates across {eff_workers} PoB2 workers...")

    if eff_workers <= 1 or len(chunk_payloads) <= 1:
        for pl in chunk_payloads:
            all_findings.extend(_run_probe_chunk(pl))
            done_probes += len(pl["probes"])
            if progress_cb:
                progress_cb(done_probes, total_probes, f"Probed {done_probes}/{total_probes} ({len(all_findings)} hits)")
    else:
        with ProcessPoolExecutor(max_workers=eff_workers) as pool:
            fut_to_len = {pool.submit(_run_probe_chunk, pl): len(pl["probes"]) for pl in chunk_payloads}
            for fut in as_completed(fut_to_len):
                n_ch = fut_to_len[fut]
                try:
                    all_findings.extend(fut.result())
                except Exception:
                    pass
                done_probes += n_ch
                if progress_cb:
                    progress_cb(done_probes, total_probes, f"Probed {done_probes}/{total_probes} ({len(all_findings)} hits)")

    raw_blueprints = [_finding_to_blueprint(game_data, f) for f in all_findings]
    official_raw = [bp for bp in raw_blueprints if int(bp.rule_tier) == 1]
    experimental_raw = [bp for bp in raw_blueprints if int(bp.rule_tier) == 2]

    top_pair_blueprints = _deduplicate_and_rank_blueprints(official_raw, top_k=max(1, int(top_k)))

    # Stage 3 (Paper #7 — Kang et al. NeurIPS 2024 Sparse Mobius Transform in log-space):
    # Expand top surviving 2-piece pairs (A, B) against tag-bridging 3rd pieces C and compute
    # exact 3rd-order Mobius log-interaction a_{A,B,C} + total triple superadditivity!
    if top_pair_blueprints and max_probes >= 200:
        if progress_cb:
            progress_cb(total_probes, total_probes, "Stage 3: Running Sparse Mobius 3-piece triple expansion...")
        pair_cap = 36 if max_probes >= 3000 else 12
        triple_bps = _expand_mobius_triples(
            game_data=game_data,
            economy=econ,
            tier=tier,
            pair_blueprints=top_pair_blueprints[:pair_cap],
            workers=eff_workers,
            min_synergy=float(min_synergy),
        )
        if triple_bps:
            official_raw.extend(bp for bp in triple_bps if int(bp.rule_tier) == 1)

    top_blueprints = _deduplicate_and_rank_blueprints(official_raw, top_k=max(1, int(top_k)))
    save_discovered_combos(top_blueprints, cache_dir=cache_dir, tree_version=game_data.tree_version)
    if include_experimental:
        top_exp = _deduplicate_and_rank_blueprints(experimental_raw, top_k=max(1, int(top_k)))
        save_experimental_combos(top_exp, cache_dir=cache_dir, tree_version=game_data.tree_version)

    if progress_cb:
        progress_cb(total_probes, total_probes, f"Discovered {len(top_blueprints)} verified combos")

    return top_blueprints


def _run_mobius_triple_chunk(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Worker entrypoint: evaluate 3rd-order Sparse Mobius log-interactions for (A, B, C) triples."""
    worker = _get_discovery_worker()
    triples: list[dict[str, Any]] = payload["triples"]
    tier_name: str = payload["tier_name"]
    min_synergy: float = float(payload["min_synergy"])
    eval_cache: dict[tuple[Any, ...], tuple[float, float]] = {}
    hits: list[dict[str, Any]] = []

    def _ev(key: tuple[Any, ...], spec: dict[str, Any]) -> tuple[float, float]:
        got = eval_cache.get(key)
        if got is not None:
            return got
        res = _eval_with_honest_ailments(worker, spec, check_ailments=True)
        val = (float(res.stats.effective_dps) if res.ok else 0.0, float(res.stats.total_ehp) if res.ok else 0.0)
        eval_cache[key] = val
        return val

    for tr in triples:
        cls_id = int(tr["class_id"])
        asc_id = int(tr["ascendancy_id"])
        start_nid = int(tr["start_node_id"])
        base_items = tr["base_items"]
        main_group = tr["main_group"]
        sk_key = (tr["ascendancy_name"], tr["skill_name"], tr["weapon_type"])
        pieces = tr["pieces_spec"]  # list of 3 dicts: {"kind": "unique"|"keystone"|"axis", ...}

        def _apply_subset(mask: int) -> dict[str, Any]:
            items = _inject_screening_mod(base_items, "+200 to all Attributes")
            nodes = [start_nid]
            avoid: list[str] = []
            for bit in range(3):
                if not (mask & (1 << bit)):
                    continue
                pc = pieces[bit]
                if pc["kind"] == "unique":
                    slot = pc["slot"]
                    raw_u = format_unique_for_pob(pc["raw"], slot=slot, tier_name=tier_name)
                    items = _replace_item_slot(items, slot, raw_u)
                    avoid.append(slot)
            for bit in range(3):
                if not (mask & (1 << bit)):
                    continue
                pc = pieces[bit]
                if pc["kind"] == "axis":
                    synth_mod, _ = _STAT_AXIS_SYNTHETIC_MODS[pc["axis"]]
                    items = _inject_screening_mod(items, synth_mod, avoid_slots=tuple(avoid))
                elif pc["kind"] == "keystone":
                    nodes.append(int(pc["node_id"]))
            return {
                "level": 95,
                "classId": cls_id,
                "ascendancyId": asc_id,
                "nodes": nodes,
                "items": items,
                "skills": [main_group],
                "mainSocketGroup": 1,
                "config": dict(HONEST_BOSS_CONFIG),
                "includeExports": False,
            }

        def _subset_key(mask: int) -> tuple[Any, ...]:
            tags = tuple(pieces[b]["name"] for b in range(3) if mask & (1 << b))
            return ("m3", sk_key, tags)

        vals = {}
        for m in (0, 1, 2, 4, 3, 5, 6, 7):
            vals[m] = _ev(_subset_key(m), _apply_subset(m))

        d0 = max(1.0, vals[0][0])
        da, db, dc = max(1.0, vals[1][0]), max(1.0, vals[2][0]), max(1.0, vals[4][0])
        dab, dac, dbc = max(1.0, vals[3][0]), max(1.0, vals[5][0]), max(1.0, vals[6][0])
        dabc = max(1.0, vals[7][0])
        if dabc <= 10.0 or dabc < max(dab, dac, dbc) * 1.15:
            continue

        # Exact 3rd-order Mobius coefficient in log-space (Paper #7: Kang et al. NeurIPS 2024):
        # a_{ABC} = log(d_ABC) - log(d_AB) - log(d_AC) - log(d_BC) + log(d_A) + log(d_B) + log(d_C) - log(d_0)
        mobius_3_log = (
            math.log(dabc) - math.log(dab) - math.log(dac) - math.log(dbc)
            + math.log(da) + math.log(db) + math.log(dc) - math.log(d0)
        )
        mobius_3 = math.exp(max(-4.0, min(4.0, mobius_3_log)))
        triple_superadd = (dabc * d0 * d0) / max(1.0, da * db * dc)
        dps_lift = dabc / d0
        ehp_lift = max(1.0, vals[7][1]) / max(1.0, vals[0][1])

        if (mobius_3 >= 1.10 or triple_superadd >= max(1.38, min_synergy * 1.18)) and dps_lift >= 1.45:
            locked_u = [pc["name"] for pc in pieces if pc["kind"] == "unique"]
            locked_ks = [pc["name"] for pc in pieces if pc["kind"] == "keystone"]
            axes = [pc["axis"] for pc in pieces if pc["kind"] == "axis"]
            pnames = [pc["label"] for pc in pieces]
            hits.append({
                "ascendancy_name": tr["ascendancy_name"],
                "main_skill": tr["skill_name"],
                "locked_uniques": locked_u,
                "locked_keystones": locked_ks,
                "stat_axis": axes[0] if axes else "",
                "synergy_ratio": round(max(triple_superadd, mobius_3), 3),
                "mobius_3": round(mobius_3, 3),
                "dps_lift": round(dps_lift, 3),
                "ehp_lift": round(ehp_lift, 3),
                "baseline_dps": round(d0, 1),
                "combo_dps": round(dabc, 1),
                "pieces": pnames,
                "label": " + ".join(pnames),
                "summary": (
                    f"3-piece Mobius synergy ({triple_superadd:.2f}x total, {mobius_3:.2f}x 3rd-order Mobius, "
                    f"{dps_lift:.2f}x DPS lift) on {tr['ascendancy_name']} {tr['skill_name']}"
                ),
            })
    return hits


def _expand_mobius_triples(
    game_data: GameData,
    economy: EconomySnapshot,
    tier: BudgetTier,
    pair_blueprints: list[ComboBlueprint],
    workers: int = 8,
    min_synergy: float = 1.18,
    max_triples: int = 96,
) -> list[ComboBlueprint]:
    """Generate and screen tag-bridging 3-piece (A, B, C) triples around Stage-2 winning pairs."""
    uniques = _index_budget_uniques(game_data, economy, tier)
    keystones = _index_keystones(game_data)
    ks_by_name = {k["name"].lower(): k for k in keystones}
    u_by_name = {u["name"].lower(): u for u in uniques}
    asc_map: dict[str, tuple[int, int, int]] = {}
    for cls in game_data.classes.values():
        for asc in cls.ascendancies:
            asc_map[asc.name.lower()] = (cls.id, asc.id, cls.start_node_id)

    triples: list[dict[str, Any]] = []
    seen_sig: set[tuple[str, str, tuple[str, ...]]] = set()

    _CAT_TO_SLOT: dict[str, str] = {
        "body": "Body Armour",
        "helmet": "Helmet",
        "gloves": "Gloves",
        "boots": "Boots",
        "belt": "Belt",
        "amulet": "Amulet",
        "ring": "Ring 1",
        "shield": "Weapon 2",
        "focus": "Weapon 2",
        "quiver": "Weapon 2",
    }

    def _slot_of(um: dict[str, Any]) -> str:
        cat = str(um.get("category", "")).strip().lower()
        return _CAT_TO_SLOT.get(cat, "Weapon 1")

    for bp in pair_blueprints:
        if len(triples) >= max_triples:
            break
        asc_ids = asc_map.get(bp.ascendancy_name.lower())
        gem = game_data.active_gems_by_name.get(bp.main_skill) or game_data.gems_by_name.get(bp.main_skill)
        if not asc_ids or gem is None:
            continue

        # Reconstruct pieces A and B from the 2-piece blueprint
        base_pieces: list[dict[str, Any]] = []
        used_slots: set[str] = set()
        used_names: set[str] = set()
        bp_tags: set[str] = set()
        for un in bp.locked_uniques:
            um = u_by_name.get(un.lower())
            if um:
                uslot = _slot_of(um)
                base_pieces.append({"kind": "unique", "name": um["name"], "label": um["name"], "slot": uslot, "raw": um["raw"]})
                used_slots.add(uslot)
                used_names.add(um["name"].lower())
                bp_tags |= set(um.get("tags") or ())
        for kn in bp.locked_keystones:
            km = ks_by_name.get(kn.lower())
            if km:
                base_pieces.append({"kind": "keystone", "name": km["name"], "label": km["name"], "node_id": km["id"]})
                used_names.add(km["name"].lower())
                bp_tags |= set(km.get("tags") or ())
        if bp.stat_axis and bp.stat_axis in _STAT_AXIS_SYNTHETIC_MODS:
            _, axis_lbl = _STAT_AXIS_SYNTHETIC_MODS[bp.stat_axis]
            base_pieces.append({"kind": "axis", "name": bp.stat_axis, "label": axis_lbl, "axis": bp.stat_axis})
            bp_tags.add(bp.stat_axis)
            bp_tags.add("attr_stack")

        if len(base_pieces) != 2:
            continue

        # Find up to 6 complementary tag-bridging 3rd pieces C (different slot unique or keystone)
        cands_c: list[tuple[int, dict[str, Any]]] = []
        for um in uniques:
            uslot = _slot_of(um)
            if um["name"].lower() in used_names or uslot in used_slots:
                continue
            utags = set(um.get("tags") or ())
            overlap = len(utags & bp_tags)
            if overlap <= 0:
                continue
            cands_c.append((overlap, {"kind": "unique", "name": um["name"], "label": um["name"], "slot": uslot, "raw": um["raw"]}))
        for km in keystones:
            if km["name"].lower() in used_names:
                continue
            ktags = set(km.get("tags") or ())
            overlap = len(ktags & bp_tags)
            if overlap <= 0:
                continue
            cands_c.append((overlap, {"kind": "keystone", "name": km["name"], "label": km["name"], "node_id": km["id"]}))

        cands_c.sort(key=lambda x: x[0], reverse=True)
        if not cands_c:
            continue

        # Build screening skeleton once for this pair
        gear = synthesize_gear_plan(
            game_data=game_data, main_gem=gem, tier_name=tier.rare_tier, char_level=95,
            ascendancy_name=bp.ascendancy_name, empty_offhand=bp.empty_offhand,
            giants_blood_shield=bp.giants_blood_shield,
        )
        compat_sups = game_data.get_compatible_supports(gem, max_level=95, limit=5, allow_lineage=False)
        main_group = {
            "label": "Main Skill",
            "enabled": True,
            "includeInFullDPS": True,
            "gems": [
                {"id": gem.id, "name": gem.name, "level": tier.gem_level, "quality": tier.gem_quality, "count": 8 if "minion" in gem.tags else 1},
                *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in compat_sups[:4]],
            ],
        }

        for _ov, pc_c in cands_c[:6]:
            sig = (bp.ascendancy_name, bp.main_skill, tuple(sorted(p["name"] for p in [*base_pieces, pc_c])))
            if sig in seen_sig:
                continue
            seen_sig.add(sig)
            triples.append({
                "class_id": asc_ids[0],
                "ascendancy_id": asc_ids[1],
                "start_node_id": asc_ids[2],
                "ascendancy_name": bp.ascendancy_name,
                "skill_name": bp.main_skill,
                "weapon_type": gear.weapon_type,
                "base_items": list(gear.items),
                "main_group": main_group,
                "pieces_spec": [*base_pieces, pc_c],
            })
            if len(triples) >= max_triples:
                break

    if not triples:
        return []

    chunk_sz = max(4, (len(triples) + max(1, workers) - 1) // max(1, workers))
    payloads = [
        {"triples": triples[i : i + chunk_sz], "tier_name": tier.rare_tier, "min_synergy": min_synergy}
        for i in range(0, len(triples), chunk_sz)
    ]
    raw_hits: list[dict[str, Any]] = []
    if workers <= 1 or len(payloads) <= 1:
        for pl in payloads:
            raw_hits.extend(_run_mobius_triple_chunk(pl))
    else:
        with ProcessPoolExecutor(max_workers=min(workers, len(payloads))) as pool:
            for fut in as_completed([pool.submit(_run_mobius_triple_chunk, pl) for pl in payloads]):
                try:
                    raw_hits.extend(fut.result())
                except Exception:
                    pass

    out_bps: list[ComboBlueprint] = []
    for h in raw_hits:
        cid = _make_combo_id(h["ascendancy_name"], h["main_skill"], h["pieces"])
        out_bps.append(
            ComboBlueprint(
                id=cid,
                label=h["label"],
                ascendancy_name=h["ascendancy_name"],
                main_skill=h["main_skill"],
                locked_uniques=h["locked_uniques"],
                locked_keystones=h["locked_keystones"],
                stat_axis=h["stat_axis"],
                synergy_ratio=h["synergy_ratio"],
                dps_lift=h["dps_lift"],
                ehp_lift=h["ehp_lift"],
                baseline_dps=h["baseline_dps"],
                combo_dps=h["combo_dps"],
                summary=h["summary"],
                pieces=h["pieces"],
            )
        )
    return out_bps
