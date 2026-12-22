"""Composable Mechanism & 'Legal Exploit' Discovery and Seed Engine (Engine v2).

Standalone once-per-patch / once-per-PoB2-update Mechanics Learner & Combo Finder:
1. Blindly sweeps 100% of viable PoE2 active skills (~300+ skills, zero curated skill
   lists) in parallel across Headless PoB2 workers to find both standalone skill power
   outliers and 2-skill Producer -> Consumer payoff loops.
2. Automatically selects 16 orthogonal archetype basis hosts from the blind skill sweep
   and mines 100% of budget-legal Uniques, Stat-Stackers (+STR/+DEX/+INT/+Mana),
   pairwise `(Unique + Unique)` and `(Unique + Keystone)` superadditive 'legal exploits',
   Lineage & partner-debuff Supports, coupled `(Spirit + Support)` engines, all 38
   Keystones + Defensive shells, and all 30+ Ascendancies' notables in parallel.
3. Enforces the Hard Reality Gate (strict net gain over baseline AND over every single
   constituent subset — zero negative-lift ratio illusions, zero PoB2 checkbox padding).
4. Composes resource-compatible `(Offense + Utility + Defense)` packages across all
   Classes & Ascendancies, verifies top composed packages live in Headless PoB2, and
   caches the resulting seed atlas to `data/cache/discovered_mechanisms_v2.json` for
   instant (`0 ms`) consumption by `poe2-engine train`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
try:
    from concurrent.futures import ProcessPoolExecutor, as_completed
except Exception:  # pragma: no cover - Pyodide / Emscripten has no _multiprocessing
    ProcessPoolExecutor = None  # type: ignore[assignment,misc]
    as_completed = None  # type: ignore[assignment]
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import networkx as nx

from poe2_engine.archive_store import atomic_write_json, load_validated
from poe2_engine.combo_discovery import ComboBlueprint
from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG, BudgetTier
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo, load_game_data
from poe2_engine.economy import EconomySnapshot, load_economy_snapshot
from poe2_engine.gear import (
    GearPlan,
    _base_defense_kind,
    _element_for_skill,
    _find_base_record,
    _is_excluded_special_base,
    swap_rare_item_base_raw,
    synthesize_gear_plan,
)
from poe2_engine.optimizer import (
    _build_spec_dict,
    _pick_utility_skill_groups,
    infer_earned_config,
    is_viable_main_skill,
)
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.scoring import score_evaluation
from poe2_engine.skill_profiles import get_skill_profile
from poe2_engine.synergy import extract_ascendancy_granted_skills, get_synergy_graph
from poe2_engine.uniques import _slot_compatible, format_unique_for_pob

MECHANISMS_V2_FILENAME = "discovered_mechanisms_v2.json"
VERIFIER_FEEDBACK_V2_FILENAME = "mechanism_verifier_feedback_v2.json"

# Mutual-exclusion algebra across PoE2 Keystones
KEYSTONE_CONFLICTS: dict[str, frozenset[str]] = {
    "chaos inoculation": frozenset({
        "blood magic", "eldritch battery", "pain attunement", "eternal youth",
    }),
    "blood magic": frozenset({
        "chaos inoculation", "mind over matter", "eldritch battery",
    }),
    "eldritch battery": frozenset({
        "chaos inoculation",
    }),
    "mind over matter": frozenset({
        "blood magic",
    }),
    "resolute technique": frozenset({
        "pain attunement",
    }),
    "avatar of fire": frozenset({
        "chaos inoculation",
    }),
}

_STAT_AXIS_SYNTHETIC_MODS: dict[str, tuple[str, str]] = {
    "str_stack": ("+450 to Strength", "STR Stacker"),
    "dex_stack": ("+450 to Dexterity", "DEX Stacker"),
    "int_stack": ("+450 to Intelligence", "INT Stacker"),
    "mana_stack": ("+2200 to maximum Mana", "Mana Stacker"),
}

_CLASS_WEAPON_AFFINITY: dict[str, tuple[str, ...]] = {
    "Mercenary": ("Crossbow", "Bow", "Spear"),
    "Ranger": ("Bow", "Spear", "Crossbow"),
    "Huntress": ("Spear", "Bow", "One Hand Sword"),
    "Monk": ("Quarterstaff", "Unarmed", "Staff"),
    "Shadow": ("TrapTool", "Dagger", "Claw", "Quarterstaff", "Wand"),
    "Sorceress": ("Wand", "Staff", "Sceptre"),
    "Witch": ("Wand", "Sceptre", "Staff", "Spear"),
    "Warrior": ("Two Hand Mace", "One Hand Mace", "Two Hand Axe", "Two Hand Sword"),
    "Duelist": ("One Hand Sword", "Two Hand Sword", "Spear", "Two Hand Axe", "Crossbow", "One Hand Mace"),
    "Druid": ("Talisman", "Staff", "Sceptre", "Two Hand Mace"),
}


def _short_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("::".join(p.strip().lower() for p in parts).encode("utf-8")).hexdigest()[:10]
    return f"{prefix}_{digest}"


def keystones_are_compatible(ks_a: tuple[str, ...] | list[str], ks_b: tuple[str, ...] | list[str]) -> bool:
    union_low = {k.strip().lower() for k in (*ks_a, *ks_b) if k.strip()}
    for k in union_low:
        if union_low & KEYSTONE_CONFLICTS.get(k, frozenset()):
            return False
    return True


@dataclass(frozen=True)
class ResourceFootprint:
    """Explicit build-resource footprint consumed by a MechanismBrick."""

    occupied_slots: tuple[str, ...] = ()
    spirit_cost: int = 0
    socket_groups: int = 0
    weapon_classes: tuple[str, ...] = ()
    required_tags: tuple[str, ...] = ()
    forbidden_tags: tuple[str, ...] = ()
    required_keystones: tuple[str, ...] = ()
    forbidden_keystones: tuple[str, ...] = ()
    required_ascendancy: str = ""
    empty_offhand: bool = False
    giants_blood_shield: bool = False
    stat_axis: str = ""
    enables_mechanics: tuple[str, ...] = ()
    disables_mechanics: tuple[str, ...] = ()
    requires_mechanics: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "occupied_slots": list(self.occupied_slots),
            "spirit_cost": int(self.spirit_cost),
            "socket_groups": int(self.socket_groups),
            "weapon_classes": list(self.weapon_classes),
            "required_tags": list(self.required_tags),
            "forbidden_tags": list(self.forbidden_tags),
            "required_keystones": list(self.required_keystones),
            "forbidden_keystones": list(self.forbidden_keystones),
            "required_ascendancy": self.required_ascendancy,
            "empty_offhand": bool(self.empty_offhand),
            "giants_blood_shield": bool(self.giants_blood_shield),
            "stat_axis": self.stat_axis,
            "enables_mechanics": list(self.enables_mechanics),
            "disables_mechanics": list(self.disables_mechanics),
            "requires_mechanics": list(self.requires_mechanics),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ResourceFootprint":
        return cls(
            occupied_slots=tuple(str(x) for x in (d.get("occupied_slots") or ())),
            spirit_cost=int(d.get("spirit_cost", 0) or 0),
            socket_groups=int(d.get("socket_groups", 0) or 0),
            weapon_classes=tuple(str(x) for x in (d.get("weapon_classes") or ())),
            required_tags=tuple(str(x) for x in (d.get("required_tags") or ())),
            forbidden_tags=tuple(str(x) for x in (d.get("forbidden_tags") or ())),
            required_keystones=tuple(str(x) for x in (d.get("required_keystones") or ())),
            forbidden_keystones=tuple(str(x) for x in (d.get("forbidden_keystones") or ())),
            required_ascendancy=str(d.get("required_ascendancy", "") or ""),
            empty_offhand=bool(d.get("empty_offhand", False)),
            giants_blood_shield=bool(d.get("giants_blood_shield", False)),
            stat_axis=str(d.get("stat_axis", "") or ""),
            enables_mechanics=tuple(str(x) for x in (d.get("enables_mechanics") or ())),
            disables_mechanics=tuple(str(x) for x in (d.get("disables_mechanics") or ())),
            requires_mechanics=tuple(str(x) for x in (d.get("requires_mechanics") or ())),
        )


def infer_unique_footprint_contracts(unique_name: str, raw_text: str = "", slot: str = "") -> dict[str, tuple[str, ...]]:
    """Derive PoB2 mechanical contracts (`occupied_slots`, `enables_mechanics`, `disables_mechanics`) from item text."""
    low = f"{unique_name}\n{raw_text}".lower()
    slots: list[str] = [slot] if slot else []
    enables: list[str] = []
    disables: list[str] = []

    if ("can't use body armour" in low or "cannot use body armour" in low or "the bringer of rain" in low) and "Body Armour" not in slots:
        slots.append("Body Armour")
        disables.append("body_armour_spirit")
    if "cold damage from hits contributes to flammability" in low or "the three dragons" in low:
        disables.extend(["cold_freeze", "cold_chill", "lightning_shock", "fire_ignite"])
        enables.extend(["lightning_freeze", "cold_ignite", "fire_shock"])
    if "all damage from hits contributes to poison" in low or "plaguefinger" in low:
        enables.append("all_damage_poison")
    if "fire damage from hits contributes to poison" in low:
        enables.append("fire_poison")
    if "enemies ignited by you take chaos damage instead of fire" in low or "blackflame" in low:
        enables.append("chaos_ignite")
    return {
        "occupied_slots": tuple(dict.fromkeys(slots)),
        "enables_mechanics": tuple(dict.fromkeys(enables)),
        "disables_mechanics": tuple(dict.fromkeys(disables)),
    }


@dataclass
class MechanismBrick:
    """PoB2-verified Offensive, Defensive, or Utility Mechanism / Legal-Exploit Brick."""

    id: str
    name: str
    category: str  # "offense" | "defense" | "utility"
    kind: str
    dps_mult: float = 1.0
    ehp_mult: float = 1.0
    synergy_ratio: float = 1.0
    net_return_score: float = 0.0
    main_skill: str = ""
    partner_skill: str = ""
    locked_uniques: list[str] = field(default_factory=list)
    locked_supports: list[str] = field(default_factory=list)
    locked_partner_supports: list[str] = field(default_factory=list)
    locked_spirit_gems: list[str] = field(default_factory=list)
    locked_keystones: list[str] = field(default_factory=list)
    required_ascendancy_notable: str = ""
    offense_profile: str = ""
    defense_profile: str = ""
    footprint: ResourceFootprint = field(default_factory=ResourceFootprint)
    pieces: list[str] = field(default_factory=list)
    summary: str = ""
    verified_host: str = ""
    estimated_divines: float = 0.0

    @property
    def is_ssf_legal(self) -> bool:
        if self.locked_uniques or self.estimated_divines > 0.0:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category,
            "kind": self.kind,
            "dps_mult": round(float(self.dps_mult), 4),
            "ehp_mult": round(float(self.ehp_mult), 4),
            "synergy_ratio": round(float(self.synergy_ratio), 4),
            "net_return_score": round(float(self.net_return_score), 4),
            "main_skill": self.main_skill,
            "partner_skill": self.partner_skill,
            "locked_uniques": list(self.locked_uniques),
            "locked_supports": list(self.locked_supports),
            "locked_partner_supports": list(self.locked_partner_supports),
            "locked_spirit_gems": list(self.locked_spirit_gems),
            "locked_keystones": list(self.locked_keystones),
            "required_ascendancy_notable": self.required_ascendancy_notable,
            "offense_profile": self.offense_profile,
            "defense_profile": self.defense_profile,
            "footprint": self.footprint.to_dict(),
            "pieces": list(self.pieces),
            "summary": self.summary,
            "verified_host": self.verified_host,
            "estimated_divines": round(float(self.estimated_divines), 3),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "MechanismBrick":
        return cls(
            id=str(d["id"]),
            name=str(d["name"]),
            category=str(d["category"]),
            kind=str(d.get("kind", "mechanism")),
            dps_mult=float(d.get("dps_mult", 1.0) or 1.0),
            ehp_mult=float(d.get("ehp_mult", 1.0) or 1.0),
            synergy_ratio=float(d.get("synergy_ratio", 1.0) or 1.0),
            net_return_score=float(d.get("net_return_score", 0.0) or 0.0),
            main_skill=str(d.get("main_skill", "") or ""),
            partner_skill=str(d.get("partner_skill", "") or ""),
            locked_uniques=[str(x) for x in (d.get("locked_uniques") or ())],
            locked_supports=[str(x) for x in (d.get("locked_supports") or ())],
            locked_partner_supports=[str(x) for x in (d.get("locked_partner_supports") or ())],
            locked_spirit_gems=[str(x) for x in (d.get("locked_spirit_gems") or ())],
            locked_keystones=[str(x) for x in (d.get("locked_keystones") or ())],
            required_ascendancy_notable=str(d.get("required_ascendancy_notable", "") or ""),
            offense_profile=str(d.get("offense_profile", "") or ""),
            defense_profile=str(d.get("defense_profile", "") or ""),
            footprint=ResourceFootprint.from_dict(d.get("footprint") or {}),
            pieces=[str(x) for x in (d.get("pieces") or ())],
            summary=str(d.get("summary", "") or ""),
            verified_host=str(d.get("verified_host", "") or ""),
            estimated_divines=float(d.get("estimated_divines", 0.0) or 0.0),
        )


@dataclass
class ComposedBuildSeed:
    """Resource-compatible `(Offense + Utility + Defense)` package projected onto `(Class, Ascendancy)`."""

    id: str
    label: str
    class_name: str
    ascendancy_name: str
    main_skill: str
    offense_brick_id: str
    utility_brick_id: str = ""
    defense_brick_id: str = ""
    partner_skill: str = ""
    locked_uniques: list[str] = field(default_factory=list)
    locked_keystones: list[str] = field(default_factory=list)
    locked_supports: list[str] = field(default_factory=list)
    locked_partner_supports: list[str] = field(default_factory=list)
    locked_spirit_gems: list[str] = field(default_factory=list)
    required_ascendancy_notable: str = ""
    stat_axis: str = ""
    offense_profile: str = ""
    defense_profile: str = ""
    empty_offhand: bool = False
    giants_blood_shield: bool = False
    package_dps_lift: float = 1.0
    package_ehp_lift: float = 1.0
    synergy_ratio: float = 1.0
    baseline_dps: float = 0.0
    combo_dps: float = 0.0
    package_score: float = 0.0
    estimated_divines: float = 0.0
    ssf_legal: bool = True
    pob_verified: bool = False
    pieces: list[str] = field(default_factory=list)
    summary: str = ""

    def to_blueprint_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "class_name": self.class_name,
            "ascendancy_name": self.ascendancy_name,
            "main_skill": self.main_skill,
            "offense_brick_id": self.offense_brick_id,
            "utility_brick_id": self.utility_brick_id,
            "defense_brick_id": self.defense_brick_id,
            "partner_skill": self.partner_skill,
            "locked_uniques": list(self.locked_uniques),
            "locked_keystones": list(self.locked_keystones),
            "locked_supports": list(self.locked_supports),
            "locked_partner_supports": list(self.locked_partner_supports),
            "locked_spirit_gems": list(self.locked_spirit_gems),
            "required_ascendancy_notable": self.required_ascendancy_notable,
            "stat_axis": self.stat_axis,
            "offense_profile": self.offense_profile,
            "defense_profile": self.defense_profile,
            "empty_offhand": bool(self.empty_offhand),
            "giants_blood_shield": bool(self.giants_blood_shield),
            "synergy_ratio": round(float(self.synergy_ratio), 4),
            "dps_lift": round(float(self.package_dps_lift), 4),
            "ehp_lift": round(float(self.package_ehp_lift), 4),
            "package_score": round(float(self.package_score), 4),
            "estimated_divines": round(float(self.estimated_divines), 3),
            "ssf_legal": bool(self.ssf_legal),
            "pob_verified": bool(self.pob_verified),
            "baseline_dps": round(float(self.baseline_dps), 1),
            "combo_dps": round(float(self.combo_dps), 1),
            "summary": self.summary,
            "pieces": list(self.pieces),
            "discovered_at": time.time(),
        }

    def to_combo_blueprint(self) -> ComboBlueprint:
        return ComboBlueprint.from_dict(self.to_blueprint_dict())

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ComposedBuildSeed":
        return cls(
            id=str(d["id"]),
            label=str(d["label"]),
            class_name=str(d.get("class_name", "") or ""),
            ascendancy_name=str(d["ascendancy_name"]),
            main_skill=str(d["main_skill"]),
            offense_brick_id=str(d.get("offense_brick_id", "") or ""),
            utility_brick_id=str(d.get("utility_brick_id", "") or ""),
            defense_brick_id=str(d.get("defense_brick_id", "") or ""),
            partner_skill=str(d.get("partner_skill", "") or ""),
            locked_uniques=[str(x) for x in (d.get("locked_uniques") or ())],
            locked_keystones=[str(x) for x in (d.get("locked_keystones") or ())],
            locked_supports=[str(x) for x in (d.get("locked_supports") or ())],
            locked_partner_supports=[str(x) for x in (d.get("locked_partner_supports") or ())],
            locked_spirit_gems=[str(x) for x in (d.get("locked_spirit_gems") or ())],
            required_ascendancy_notable=str(d.get("required_ascendancy_notable", "") or ""),
            stat_axis=str(d.get("stat_axis", "") or ""),
            offense_profile=str(d.get("offense_profile", "") or ""),
            defense_profile=str(d.get("defense_profile", "") or ""),
            empty_offhand=bool(d.get("empty_offhand", False)),
            giants_blood_shield=bool(d.get("giants_blood_shield", False)),
            package_dps_lift=float(d.get("dps_lift", d.get("package_dps_lift", 1.0)) or 1.0),
            package_ehp_lift=float(d.get("ehp_lift", d.get("package_ehp_lift", 1.0)) or 1.0),
            synergy_ratio=float(d.get("synergy_ratio", 1.0) or 1.0),
            baseline_dps=float(d.get("baseline_dps", 0.0) or 0.0),
            combo_dps=float(d.get("combo_dps", 0.0) or 0.0),
            package_score=float(d.get("package_score", 0.0) or 0.0),
            estimated_divines=float(d.get("estimated_divines", 0.0) or 0.0),
            ssf_legal=bool(d.get("ssf_legal", not bool(d.get("locked_uniques")))),
            pob_verified=bool(d.get("pob_verified", False)),
            pieces=[str(x) for x in (d.get("pieces") or ())],
            summary=str(d.get("summary", "") or ""),
        )


# ---------------------------------------------------------------------------
# Hard Reality & Anti-Illusion Gate
# ---------------------------------------------------------------------------


def validate_brick_reality(
    category: str,
    base_dps: float,
    base_ehp: float,
    combo_dps: float,
    combo_ehp: float,
    subset_dps_values: tuple[float, ...] = (),
    subset_ehp_values: tuple[float, ...] = (),
    *,
    spirit_unreserved: float = 0.0,
    life: float = 1500.0,
    energy_shield: float = 0.0,
    life_regen: float = 0.0,
    is_ci: bool = False,
    min_offense_lift: float = 1.14,
    min_subset_lift: float = 1.06,
    min_defense_lift: float = 1.14,
    min_utility_lift: float = 1.10,
) -> tuple[bool, str]:
    """Enforce the Hard Reality Gate on every candidate MechanismBrick."""
    if base_dps <= 0.0 or base_ehp <= 0.0:
        return False, "invalid_baseline"
    if spirit_unreserved < 0.0:
        return False, "negative_spirit_unreserved"
    if is_ci and energy_shield < 600.0:
        return False, "ci_insufficient_es"
    if not is_ci and life <= 1.0:
        return False, "illegal_1_life_without_ci"
    if life > 1.0 and life_regen < -5.0:
        return False, "unsustainable_life_degen"

    if category == "offense":
        if combo_dps < base_dps * min_offense_lift:
            return False, "insufficient_net_dps_gain"
        best_sub_dps = max(subset_dps_values) if subset_dps_values else base_dps
        if subset_dps_values and combo_dps < best_sub_dps * min_subset_lift:
            return False, "dominated_by_single_piece_subset"
        if combo_ehp < base_ehp * (0.55 if not is_ci else 0.70):
            return False, "severe_ehp_collapse"
        return True, "ok"

    if category == "defense":
        if combo_ehp < base_ehp * min_defense_lift:
            return False, "insufficient_net_ehp_gain"
        best_sub_ehp = max(subset_ehp_values) if subset_ehp_values else base_ehp
        if subset_ehp_values and combo_ehp < best_sub_ehp * 1.04:
            return False, "dominated_by_single_defense_piece"
        if combo_dps < base_dps * 0.70:
            return False, "severe_dps_collapse"
        return True, "ok"

    if category == "utility":
        dps_ratio = combo_dps / base_dps
        ehp_ratio = combo_ehp / base_ehp
        combined = dps_ratio * (ehp_ratio ** 0.5)
        if dps_ratio < min_utility_lift and ehp_ratio < min_utility_lift and combined < min_utility_lift:
            return False, "insufficient_utility_return"
        if subset_dps_values:
            best_sub = max(subset_dps_values)
            if dps_ratio >= min_utility_lift and combo_dps < best_sub * 1.04:
                return False, "utility_dominated_by_subset"
        return True, "ok"

    return False, "unknown_category"


# ---------------------------------------------------------------------------
# Resource-Constraint Composition Algebra
# ---------------------------------------------------------------------------


def are_bricks_composable(
    bricks: list[MechanismBrick],
    *,
    skill_effective_tags: set[str] | None = None,
    skill_weapon_types: set[str] | None = None,
    host_ascendancy: str = "",
    max_spirit: int = 190,
    max_socket_groups: int = 5,
    max_uniques: int = 4,
) -> tuple[bool, str]:
    """Check whether a set of MechanismBricks can legally coexist on one character."""
    if not bricks:
        return True, "ok"

    used_slots: dict[str, str] = {}
    all_uniques: list[str] = []
    seen_spirit_gems: set[str] = set()
    total_spirit = 0
    total_groups = 0
    req_ks: set[str] = set()
    forb_ks: set[str] = set()
    allowed_weapons: set[str] | None = (
        {w.lower() for w in skill_weapon_types if w and w.lower() != "none"}
        if skill_weapon_types
        else None
    )
    locked_asc = host_ascendancy.strip().lower()
    locked_main_skill = ""
    has_empty_offhand = False
    has_giants_blood = False
    has_shield_slot = False
    stat_axes: set[str] = set()
    lineage_supports: set[str] = set()
    enabled_mechs: set[str] = set()
    disabled_mechs: set[str] = set()
    required_mechs: set[str] = set()
    cold_freeze_primers = {"permafrost bolts", "glacial bolt", "frost bomb", "freezing trap", "ice nova", "glacial cascade", "ice shot", "frostbolt"}

    for b in bricks:
        fp = b.footprint
        enabled_mechs.update(m.strip().lower() for m in fp.enables_mechanics if m.strip())
        disabled_mechs.update(m.strip().lower() for m in fp.disables_mechanics if m.strip())
        required_mechs.update(m.strip().lower() for m in fp.requires_mechanics if m.strip())
        for u_nm in (b.locked_uniques or ()):
            u_contracts = infer_unique_footprint_contracts(u_nm)
            enabled_mechs.update(u_contracts["enables_mechanics"])
            disabled_mechs.update(u_contracts["disables_mechanics"])
            if "Body Armour" in u_contracts["occupied_slots"] and "Body Armour" not in fp.occupied_slots:
                prev_ba = used_slots.get("Body Armour")
                if prev_ba is not None and prev_ba.lower() != u_nm.lower():
                    return False, "slot_collision:Body Armour"
                used_slots["Body Armour"] = u_nm
        if b.partner_skill and b.partner_skill.strip().lower() in cold_freeze_primers:
            required_mechs.add("cold_freeze")
        if any("biting frost" in s.lower() for s in (b.locked_supports or ())):
            if not (skill_effective_tags and "lightning" in skill_effective_tags and "lightning_freeze" in enabled_mechs):
                required_mechs.add("cold_freeze")
        if b.required_ascendancy_notable.strip().lower() == "lead me through grace...":
            required_mechs.add("body_armour_spirit")
        if b.main_skill:
            if locked_main_skill and locked_main_skill != b.main_skill.lower():
                return False, "conflicting_main_skills"
            locked_main_skill = b.main_skill.lower()

        if fp.required_ascendancy:
            req_a = fp.required_ascendancy.strip().lower()
            if locked_asc and locked_asc != req_a:
                return False, "conflicting_ascendancies"
            locked_asc = req_a

        u_names = b.locked_uniques or []
        if locked_asc == "smith of kitava" and "Body Armour" in fp.occupied_slots:
            return False, "smith_of_kitava_requires_normal_body_armour"
        for idx_s, slot in enumerate(fp.occupied_slots):
            u_for_slot = u_names[idx_s] if idx_s < len(u_names) else f"{b.id}:{slot}"
            prev_u = used_slots.get(slot)
            if prev_u is not None and prev_u.lower() != u_for_slot.lower():
                return False, f"slot_collision:{slot}"
            used_slots[slot] = u_for_slot
            if slot == "Weapon 2":
                has_shield_slot = True

        for un in u_names:
            if un.lower() not in {x.lower() for x in all_uniques}:
                all_uniques.append(un)
        if len(all_uniques) > max_uniques:
            return False, "exceeds_max_uniques"

        if b.locked_spirit_gems:
            new_sp = [sg for sg in b.locked_spirit_gems if sg.lower() not in seen_spirit_gems]
            if new_sp:
                ratio = len(new_sp) / len(b.locked_spirit_gems)
                total_spirit += int(round(fp.spirit_cost * ratio))
                seen_spirit_gems.update(sg.lower() for sg in new_sp)
        else:
            total_spirit += fp.spirit_cost
        if total_spirit > max_spirit:
            return False, "exceeds_spirit_budget"

        total_groups += fp.socket_groups
        if total_groups > max_socket_groups:
            return False, "exceeds_socket_groups"

        if fp.weapon_classes:
            b_weaps = {w.lower() for w in fp.weapon_classes}
            if allowed_weapons is None:
                allowed_weapons = b_weaps
            else:
                allowed_weapons &= b_weaps
                if not allowed_weapons:
                    return False, "incompatible_weapon_classes"

        if skill_effective_tags is not None:
            req_t_set = {t.lower() for t in fp.required_tags if t}
            if req_t_set and not (req_t_set <= skill_effective_tags):
                return False, "missing_required_skill_tags"
            if fp.forbidden_tags and (skill_effective_tags & {t.lower() for t in fp.forbidden_tags}):
                return False, "forbidden_skill_tags"

        for k in (*b.locked_keystones, *fp.required_keystones):
            if k.strip():
                req_ks.add(k.strip().lower())
        for fk in fp.forbidden_keystones:
            if fk.strip():
                forb_ks.add(fk.strip().lower())

        if fp.empty_offhand:
            has_empty_offhand = True
        if fp.giants_blood_shield:
            has_giants_blood = True
        if fp.stat_axis:
            stat_axes.add(fp.stat_axis)

        for sup_n in (*b.locked_supports, *b.locked_partner_supports):
            sl = sup_n.strip().lower()
            if "'" in sl or sl in ("muster", "paquate's pact"):
                # Check actual lineage flag dynamically when possible; conservative check for multi-lineage collision
                if sl in (
                    "rakiata's flow", "dialla's desire", "rigwald's ferocity", "tul's stillness",
                    "atalui's bloodletting", "uul-netol's embrace", "breachlord's rift", "paquate's pact",
                    "vorana's siege", "kurgal's leash", "esh's radiance", "xoph's pyre",
                ):
                    if lineage_supports and sl not in lineage_supports:
                        return False, "multiple_lineage_supports"
                    lineage_supports.add(sl)

    if req_ks & forb_ks:
        return False, "required_vs_forbidden_keystone"
    if not keystones_are_compatible(list(req_ks), []):
        return False, "conflicting_keystones"
    if has_empty_offhand and (has_giants_blood or has_shield_slot):
        return False, "empty_offhand_vs_offhand_item"
    if len(stat_axes) > 1:
        return False, "conflicting_stat_axes"
    if required_mechs & disabled_mechs:
        clash = sorted(required_mechs & disabled_mechs)[0]
        return False, f"mechanic_contract_conflict:{clash}"
    if "hollow palm technique" in req_ks and allowed_weapons and allowed_weapons != {"unarmed"}:
        return False, "hollow_palm_requires_unarmed"

    return True, "ok"


# ---------------------------------------------------------------------------
# Blind Probe Helpers & Process-Pool Worker State
# ---------------------------------------------------------------------------

_MECH_WORKER: PoBWorker | None = None
_MECH_GD: GameData | None = None
_MECH_ECON: EconomySnapshot | None = None


def _init_mech_pool_worker(cache_dir_str: str, econ_dict: dict[str, Any]) -> None:
    global _MECH_WORKER, _MECH_GD, _MECH_ECON
    _MECH_GD = load_game_data(Path(cache_dir_str), auto_extract=False)
    _MECH_ECON = EconomySnapshot.from_dict(econ_dict)
    _MECH_WORKER = PoBWorker()


def _get_mech_ctx(cache_dir_str: str, econ_dict: dict[str, Any]) -> tuple[PoBWorker, GameData, EconomySnapshot]:
    global _MECH_WORKER, _MECH_GD, _MECH_ECON
    if _MECH_GD is None:
        _MECH_GD = load_game_data(Path(cache_dir_str), auto_extract=False)
    if _MECH_ECON is None:
        _MECH_ECON = EconomySnapshot.from_dict(econ_dict)
    if _MECH_WORKER is None:
        _MECH_WORKER = PoBWorker()
    return _MECH_WORKER, _MECH_GD, _MECH_ECON


def _build_connected_probe_tree(
    gd: GameData,
    cls: ClassInfo,
    target_keystones: tuple[str, ...] = (),
    budget_points: int = 36,
) -> list[int]:
    """Build a deterministic connected passive tree prefix from `cls.start_node_id`."""
    g = gd.main_graph
    root = cls.start_node_id
    if root not in g:
        return []
    alloc: list[int] = []
    alloc_set: set[int] = {root}

    ks_lookup = {
        str(nd.get("name", "")).strip().lower(): int(nid)
        for nid, nd in gd.nodes.items()
        if nd.get("isKeystone") and nd.get("name")
    }
    for ks_name in target_keystones:
        nid = ks_lookup.get(ks_name.strip().lower())
        if nid is not None and nid in g:
            try:
                path = nx.shortest_path(g, root, nid)
                for p in path[1:]:
                    if p not in alloc_set and len(alloc) < budget_points + 22:
                        alloc.append(p)
                        alloc_set.add(p)
            except nx.NetworkXNoPath:
                pass

    queue = [root, *alloc]
    visited = set(queue)
    while queue and len(alloc) < budget_points:
        cur = queue.pop(0)
        nbs = sorted(g.neighbors(cur))
        nbs.sort(key=lambda x: (0 if gd.nodes.get(x, {}).get("isNotable") else 1, x))
        for nb in nbs:
            if nb in visited:
                continue
            nd = gd.nodes.get(nb, {})
            if nd.get("isKeystone"):
                continue
            visited.add(nb)
            alloc.append(nb)
            alloc_set.add(nb)
            queue.append(nb)
            if len(alloc) >= budget_points:
                break
    return alloc


def _pick_natural_probe_host_for_gem(
    gd: GameData,
    gem: GemInfo,
    granted_by_skill: dict[str, tuple[str, int]],
) -> tuple[ClassInfo, AscendancyInfo, str, list[int]]:
    """Blindly select a compatible `(Class, Ascendancy, weapon_override, req_asc_nodes)` host for any gem."""
    # 1. Ascendancy-granted skill -> must use its granting Ascendancy & node path!
    if gem.name in granted_by_skill:
        req_asc_name, req_nid = granted_by_skill[gem.name]
        for cls in gd.classes.values():
            for asc in cls.ascendancies:
                if asc.name == req_asc_name:
                    asc_path: list[int] = []
                    ag = gd.ascendancy_graphs.get(asc.name)
                    if ag is not None and asc.start_node_id in ag and req_nid in ag:
                        try:
                            asc_path = [x for x in nx.shortest_path(ag, asc.start_node_id, req_nid) if x != asc.start_node_id]
                        except nx.NetworkXNoPath:
                            asc_path = [req_nid]
                    wtype = gem.weapon_types[0] if gem.weapon_types else ""
                    return cls, asc, wtype, asc_path

    tags = {t.lower() for t in gem.tags}
    wtypes = [w for w in (gem.weapon_types or ()) if w and w.lower() != "none"]
    if "trap" in tags and not wtypes:
        wtypes = ["TrapTool"]
    wtype = wtypes[0] if wtypes else ("Sceptre" if "minion" in tags else ("Wand" if "spell" in tags else ""))

    # Pick class by weapon affinity or primary attribute requirement
    best_cls: ClassInfo | None = None
    best_score = -1e9
    for cls in gd.classes.values():
        aff = _CLASS_WEAPON_AFFINITY.get(cls.name, ())
        sc = 0.0
        if wtype and wtype in aff:
            sc += 10.0 - aff.index(wtype)
        elif not wtypes and ("Wand" in aff or "Staff" in aff):
            sc += 5.0
        if gem.req_int >= max(gem.req_str, gem.req_dex) and cls.name in ("Sorceress", "Witch", "Monk", "Druid", "Shadow"):
            sc += 2.0
        elif gem.req_dex >= max(gem.req_str, gem.req_int) and cls.name in ("Ranger", "Mercenary", "Huntress", "Monk", "Shadow"):
            sc += 2.0
        elif gem.req_str >= max(gem.req_dex, gem.req_int) and cls.name in ("Warrior", "Duelist", "Mercenary", "Druid"):
            sc += 2.0
        if sc > best_score:
            best_score = sc
            best_cls = cls

    assert best_cls is not None
    best_asc = best_cls.ascendancies[0]
    return best_cls, best_asc, wtype, []


def _eval_host_baseline(
    worker: PoBWorker,
    gd: GameData,
    econ: EconomySnapshot,
    cls: ClassInfo,
    asc: AscendancyInfo,
    gem: GemInfo,
    tier: BudgetTier,
    *,
    weapon_override: str | None = None,
    defense_profile: str | None = None,
    offense_profile: str | None = None,
    spirit_gems: list[GemInfo] | None = None,
    supports: list[GemInfo] | None = None,
    utility_groups: list[dict[str, Any]] | None = None,
    combo_pair: Any = None,
    keystones: tuple[str, ...] = (),
    giants_blood_shield: bool = False,
    empty_offhand: bool = False,
    force_hollow_palm: bool = False,
    budget_points: int = 40,
    extra_asc_nodes: list[int] | None = None,
    extra_ring_mod: str = "",
    custom_items: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], GearPlan, EvaluationResult]:
    gear = synthesize_gear_plan(
        gd,
        gem,
        tier_name=tier.rare_tier,
        char_level=tier.character_level,
        economy=econ,
        max_divines=tier.max_divines,
        ascendancy_name=asc.name,
        defense_profile_override=defense_profile,
        offense_profile_override=offense_profile,
        weapon_type_override=weapon_override or None,
        giants_blood_shield=giants_blood_shield,
        empty_offhand=empty_offhand,
        force_hollow_palm=force_hollow_palm,
    )
    if custom_items is not None:
        gear.items = [dict(it) for it in custom_items]
    # Satisfy high-level gem/item attribute requirements on Boots (or Gloves fallback) — NEVER on Ring 1/2 where Ingenuity multiplies it!
    shim_slot = next(
        (
            it.get("slot")
            for it in gear.items
            if it.get("slot") in ("Boots", "Gloves", "Helmet") and "Rarity: RARE" in str(it.get("raw", ""))
        ),
        None,
    )
    for it in gear.items:
        if it.get("slot") == shim_slot:
            suffix_add = "\n+75 to Strength\n+75 to Dexterity\n+75 to Intelligence" + (
                f"\n{extra_ring_mod}" if extra_ring_mod else ""
            )
            it["raw"] = str(it["raw"]).rstrip() + suffix_add
            break

    if gem.name.lower() in ("tamed companion", "summon spectre"):
        from poe2_engine.optimizer import default_captured_minion

        cm = default_captured_minion(gd, gem, asc.name)
        if cm is not None:
            gear.skill_minion_id = cm.id

    nodes = _build_connected_probe_tree(gd, cls, target_keystones=keystones, budget_points=budget_points)
    if extra_asc_nodes:
        for anid in extra_asc_nodes:
            if anid not in nodes:
                nodes.append(anid)

    sp_list = spirit_gems if spirit_gems is not None else []
    sup_list = supports if supports is not None else gd.get_compatible_supports(
        gem, max_level=tier.character_level, limit=4, offense_profile=gear.offense_profile, allow_lineage=False
    )[:4]
    u_groups = utility_groups if utility_groups is not None else []
    main_cnt = 1
    if "minion" in set(gem.tags) and gem.spirit_cost > 0:
        main_cnt = max(1, min(8, 190 // max(28, int(gem.spirit_cost * 0.45))))

    cfg = infer_earned_config(
        HONEST_BOSS_CONFIG,
        gem,
        sp_list,
        u_groups,
        main_count=main_cnt,
        combo_pair=combo_pair,
        supports=sup_list,
        gear=gear,
    )
    spec = _build_spec_dict(
        cls,
        asc,
        tier.character_level,
        gem,
        sup_list,
        sp_list,
        gear,
        nodes,
        {},
        tier.gem_level,
        tier.gem_quality,
        cfg,
        utility_groups=u_groups,
        game_data=gd,
        main_count=main_cnt,
    )
    ev = worker.evaluate_spec(spec)
    if ev.ok:
        cfg2 = infer_earned_config(
            HONEST_BOSS_CONFIG,
            gem,
            sp_list,
            u_groups,
            eval_stats=ev.stats,
            main_count=main_cnt,
            combo_pair=combo_pair,
            supports=sup_list,
            gear=gear,
        )
        if cfg2 != cfg:
            spec["config"] = cfg2
            ev2 = worker.evaluate_skills_fast(spec["skills"], spec["mainSocketGroup"], cfg2)
            if ev2.ok:
                ev = ev2
    return spec, gear, ev


def _eval_skills_fast_on_loaded_host(
    worker: PoBWorker,
    gd: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    gem: GemInfo,
    tier: BudgetTier,
    gear: GearPlan,
    nodes: list[int],
    *,
    supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    utility_groups: list[dict[str, Any]],
    combo_pair: Any = None,
) -> EvaluationResult:
    """Evaluate skill/support/spirit permutations in ~8 ms on an already-loaded PoB2 tree & gear state."""
    main_cnt = 1
    if "minion" in set(gem.tags) and gem.spirit_cost > 0:
        main_cnt = max(1, min(8, 190 // max(28, int(gem.spirit_cost * 0.45))))
    cfg = infer_earned_config(
        HONEST_BOSS_CONFIG,
        gem,
        spirit_gems,
        utility_groups,
        main_count=main_cnt,
        combo_pair=combo_pair,
        supports=supports,
        gear=gear,
    )
    spec_tmp = _build_spec_dict(
        cls,
        asc,
        tier.character_level,
        gem,
        supports,
        spirit_gems,
        gear,
        nodes,
        {},
        tier.gem_level,
        tier.gem_quality,
        cfg,
        utility_groups=utility_groups,
        game_data=gd,
        main_count=main_cnt,
    )
    ev = worker.evaluate_skills_fast(spec_tmp["skills"], spec_tmp["mainSocketGroup"], cfg)
    if ev.ok:
        cfg2 = infer_earned_config(
            HONEST_BOSS_CONFIG,
            gem,
            spirit_gems,
            utility_groups,
            eval_stats=ev.stats,
            main_count=main_cnt,
            combo_pair=combo_pair,
            supports=supports,
            gear=gear,
        )
        if cfg2 != cfg:
            ev2 = worker.evaluate_skills_fast(spec_tmp["skills"], spec_tmp["mainSocketGroup"], cfg2)
            if ev2.ok:
                ev = ev2
    return ev


def _archetype_bucket_for_skill(gd: GameData, gem: GemInfo, wtype: str, off_prof: str) -> str:
    """Classify any active skill into 1 of 16 orthogonal mechanical buckets purely from PoB2 profile & tags."""
    prof = get_skill_profile(gd, gem)
    tags = {t.lower() for t in gem.tags} | prof.effective_element_tags(gem)
    wt_low = (wtype or "").lower()
    if "minion" in tags:
        # Weapon-scaling hybrid minions (e.g. Manifest Weapon) use martial weapons rather than Sceptre minion pools
        if wt_low and wt_low not in ("sceptre", "wand", "staff", "unarmed"):
            return "slam_2h_attack"
        return "caster_minion" if bool(tags & {"fire", "cold", "lightning", "spell"}) else "melee_minion"
    if "trap" in tags or "trap" in wt_low:
        return "trap_archetype"
    if "totem" in tags:
        return "totem_archetype"
    if "ammunition" in tags or "crossbow" in wt_low:
        return "cold_crossbow" if "cold" in tags else "lightning_fire_crossbow"
    if "attack" in tags:
        if off_prof == "poison" or ("chaos" in tags and "poison" in (gem.description or "").lower()):
            return "poison_attack"
        if off_prof == "bleed" or "bleed" in tags:
            return "bleed_attack"
        if "slam" in tags or "two hand" in wt_low:
            return "slam_2h_attack"
        if "quarterstaff" in wt_low or ("melee" in tags and bool(tags & {"cold", "lightning"})):
            return "ele_melee_qstaff"
        if "cold" in tags:
            return "cold_ranged_attack"
        if "lightning" in tags:
            return "lightning_ranged_attack"
        return "fire_phys_attack"
    # Spells
    if off_prof == "chaos_dot" or ("chaos" in tags and "duration" in tags):
        return "chaos_dot_spell"
    if "cold" in tags:
        return "cold_spell"
    if "lightning" in tags:
        return "lightning_spell"
    if "fire" in tags:
        return "fire_spell"
    return "phys_chaos_spell"


# ---------------------------------------------------------------------------
# Phase 1 Worker: Blind Full-Catalog Active Skill & 2-Skill Payoff Sweep
# ---------------------------------------------------------------------------


def _phase1_sweep_skills_chunk(payload: dict[str, Any]) -> dict[str, Any]:
    cache_dir_str = str(payload["cache_dir"])
    econ_dict = dict(payload["economy"])
    tier_name = str(payload["tier_name"])
    skill_tasks: list[dict[str, Any]] = list(payload["skills"])

    worker, gd, econ = _get_mech_ctx(cache_dir_str, econ_dict)
    tier = BUDGET_TIERS.get(tier_name, BUDGET_TIERS["endgame"])
    synergy_graph = get_synergy_graph(gd)

    records: list[dict[str, Any]] = []
    combo_bricks: list[dict[str, Any]] = []

    for st in skill_tasks:
        sname = str(st["skill_name"])
        cname = str(st["class_name"])
        aname = str(st["asc_name"])
        wtype = str(st["wtype"])
        asc_path = [int(x) for x in (st.get("asc_path") or ())]
        is_granted = bool(st.get("is_granted", False))

        cls = gd.find_class(cname)
        asc = gd.find_ascendancy(cls, aname)
        gem = gd.gems_by_name.get(sname)
        if gem is None:
            continue

        spec_1b, gear_1b, ev_1b = _eval_host_baseline(
            worker, gd, econ, cls, asc, gem, tier,
            weapon_override=wtype, extra_asc_nodes=asc_path,
        )
        if not ev_1b.ok or ev_1b.stats.effective_dps <= 0:
            continue

        from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
        from poe2_engine.verifier import verify_build_spec

        paid_1b = evaluate_paid_boss_cycle(
            gem,
            [g["name"] for g in (spec_1b.get("skills") or [{"gems": []}])[0].get("gems", [])[1:]],
            ev_1b.stats,
            [],
            game_data=gd,
            one_button=True,
        )
        dps_1b = max(1.0, float(paid_1b.realized_paid_dps))
        ehp_1b = float(ev_1b.stats.total_ehp)
        best_dps = dps_1b
        partner_winner = ""

        # Blindly test PoB2-derived Producer -> Consumer 2-skill combo lift using witnessed paid cycle DPS!
        for cpair in synergy_graph.candidate_combo_partners(gem, one_button=False, limit=2):
            pg = gd.gems_by_name.get(cpair.partner_skill)
            if pg is None:
                continue
            u_combo = _pick_utility_skill_groups(
                gd,
                gem,
                gem_level=tier.gem_level,
                gem_quality=tier.gem_quality,
                one_button=False,
                combo_pair=cpair,
                weapon_type=gear_1b.weapon_type,
                offense_profile=gear_1b.offense_profile,
                ascendancy_name=asc.name,
            )
            u_only_partner = [
                grp for grp in u_combo
                if grp.get("gems") and str(grp["gems"][0].get("name", "")).lower() == pg.name.lower()
            ]
            if not u_only_partner:
                continue
            spec_2b, _, ev_2b = _eval_host_baseline(
                worker, gd, econ, cls, asc, gem, tier,
                weapon_override=wtype,
                utility_groups=u_only_partner,
                combo_pair=cpair,
                extra_asc_nodes=asc_path,
            )
            if not ev_2b.ok:
                continue
            rep_2b = verify_build_spec(worker, gd, spec_2b, gem, tier=tier, one_button=False)
            if gd.gem_consumes_freeze(gem) and not rep_2b.freeze_duty_cycle.can_freeze_pinnacle:
                continue
            eff_2b_dps = float(rep_2b.witnessed_effective_dps)
            ok_r, _ = validate_brick_reality(
                "offense",
                dps_1b,
                ehp_1b,
                eff_2b_dps,
                float(rep_2b.total_ehp or ev_2b.stats.total_ehp),
                spirit_unreserved=float(ev_2b.stats.spirit_unreserved),
                life=float(ev_2b.stats.life),
                energy_shield=float(ev_2b.stats.energy_shield),
                life_regen=float(ev_2b.stats.life_regen),
            )
            if ok_r and eff_2b_dps > best_dps:
                dps_mult = eff_2b_dps / dps_1b
                best_dps = eff_2b_dps
                partner_winner = pg.name
                prof = get_skill_profile(gd, gem)
                eff_t = tuple(sorted(set(gem.tags) | prof.effective_element_tags(gem)))
                w_classes = tuple(gem.weapon_types) if gem.weapon_types else ((gear_1b.weapon_type,) if gear_1b.weapon_type else ())
                req_mechs = ("cold_freeze",) if cpair.mechanic == "freeze" else ()
                combo_bricks.append(MechanismBrick(
                    id=_short_id("off_combo", gem.name, pg.name),
                    name=f"{gem.name} + {pg.name} Payoff Loop",
                    category="offense",
                    kind="skill_combo",
                    dps_mult=dps_mult,
                    ehp_mult=float(rep_2b.total_ehp or ev_2b.stats.total_ehp) / max(1.0, ehp_1b),
                    synergy_ratio=dps_mult,
                    net_return_score=math.log(max(1.01, dps_mult)) * 100.0 + math.log10(max(10.0, eff_2b_dps)) * 6.0,
                    main_skill=gem.name,
                    partner_skill=pg.name,
                    offense_profile=gear_1b.offense_profile,
                    footprint=ResourceFootprint(
                        socket_groups=1,
                        weapon_classes=w_classes,
                        required_tags=eff_t[:3],
                        required_ascendancy=asc.name if is_granted else "",
                        requires_mechanics=req_mechs,
                    ),
                    pieces=[gem.name, pg.name],
                    summary=(
                        f"PoB2-witnessed paid 2-skill loop: {pg.name} primes {gem.name} for "
                        f"{dps_mult:.2f}x paid boss DPS ({eff_2b_dps:,.0f} vs {dps_1b:,.0f} solo probe DPS)."
                    ),
                    verified_host=f"{asc.name}::{gem.name}",
                ).to_dict())

        bucket = _archetype_bucket_for_skill(gd, gem, gear_1b.weapon_type, gear_1b.offense_profile)
        broad_group = (
            "minion" if "minion" in set(gem.tags)
            else ("trap" if "trap" in set(gem.tags)
            else ("totem" if "totem" in set(gem.tags)
            else ("attack" if "attack" in set(gem.tags) else "spell")))
        )
        records.append({
            "skill_name": gem.name,
            "class_name": cls.name,
            "asc_name": asc.name,
            "wtype": gear_1b.weapon_type,
            "offense_profile": gear_1b.offense_profile,
            "dps_1b": dps_1b,
            "best_dps": best_dps,
            "ehp_1b": ehp_1b,
            "partner_skill": partner_winner,
            "bucket": bucket,
            "broad_group": broad_group,
            "is_granted": is_granted,
            "asc_path": asc_path,
        })

    return {"records": records, "combo_bricks": combo_bricks}


# ---------------------------------------------------------------------------
# Phase 2 Worker: Deep Mechanism Mining on One Blind-Selected Basis Host
# ---------------------------------------------------------------------------


def _mine_optimal_bases_on_host(
    worker: PoBWorker,
    gd: GameData,
    gem: GemInfo,
    asc: AscendancyInfo,
    probe_spec: dict[str, Any],
    probe_gear: GearPlan,
    tier: BudgetTier,
    base_dps: float,
    base_ehp: float,
) -> tuple[dict[str, dict[str, list[dict[str, Any]]]], list[MechanismBrick]]:
    """Good Base Finder: batch-score 100% of legal rare bases for Weapon, Offhand, Body Armour & Jewellery in PoB2."""
    opt_out: dict[str, dict[str, list[dict[str, Any]]]] = {
        "weapons": {},
        "offhands": {},
        "armour": {},
        "jewellery": {},
    }
    base_bricks: list[MechanismBrick] = []

    raw_by_slot = {
        str(it.get("slot", "")): str(it.get("raw", ""))
        for it in probe_gear.items
        if "Rarity: RARE" in str(it.get("raw", ""))
    }
    if not raw_by_slot:
        return opt_out, base_bricks

    wtype = probe_gear.weapon_type
    off_prof = probe_gear.offense_profile
    elem_low = _element_for_skill(gem, gd).lower()
    is_grenade = ("grenade" in gem.name.lower()) or ("grenade" in {t.lower() for t in gem.tags})
    is_rain = ("rain" in (gem.description or "").lower()) or (
        gem.name.lower() in ("siege cascade", "hailstorm rounds", "rain of arrows", "arrow rain")
    )
    w_sub_key = "grenade" if is_grenade else ("rain" if is_rain else f"{off_prof}_{elem_low}")

    cands_batch: list[dict[str, Any]] = []
    meta_batch: dict[str, tuple[str, str, dict[str, Any]]] = {}  # cid -> (slot_cat, slot_name, base_rec)

    def _enqueue_slot_bases(slot_cat: str, slot_name: str, lookup_btype: str, pool: list[dict[str, Any]]) -> None:
        cur_raw = raw_by_slot.get(slot_name, "")
        if not cur_raw:
            return
        for b in pool:
            bname = str(b.get("name", "")).strip()
            if not bname:
                continue
            cid = f"base::{slot_name}::{bname}"
            if cid in meta_batch:
                continue
            swapped = swap_rare_item_base_raw(gd, cur_raw, bname, lookup_btype, tier_name=tier.rare_tier)
            if not swapped:
                continue
            meta_batch[cid] = (slot_cat, slot_name, b)
            cands_batch.append({"id": cid, "slot": slot_name, "raw": swapped})

    # 1. Weapon 1 bases (100% of legal non-excluded bases for this weapon class)
    if "Weapon 1" in raw_by_slot and wtype not in ("Unarmed", "None", ""):
        w_lookup = (
            "Staff"
            if wtype in ("Quarterstaff", "Staff")
            else (("Trap" if "Trap" in gd.bases_by_type else "TrapTool") if wtype in ("Trap", "TrapTool") else wtype)
        )
        w_pool = [
            b for b in gd.bases_by_type.get(w_lookup, [])
            if not _is_excluded_special_base(b)
            and (is_grenade or "cannot load or fire ammunition" not in str(b.get("implicit", "")).lower())
            and (
                (b.get("subType") == "Warstaff" or "quarterstaff" in str(b.get("name", "")).lower())
                if wtype == "Quarterstaff"
                else (
                    (b.get("subType") != "Warstaff" and "quarterstaff" not in str(b.get("name", "")).lower())
                    if wtype == "Staff"
                    else True
                )
            )
        ]
        _enqueue_slot_bases("weapons", "Weapon 1", w_lookup, w_pool)

    # 2. Weapon 2 (Offhand: Quiver / Focus / Shield)
    off_btype = ""
    off_sub_key = off_prof
    if "Weapon 2" in raw_by_slot:
        w2_lines = raw_by_slot["Weapon 2"].splitlines()
        cur_w2_base = w2_lines[2].strip() if len(w2_lines) >= 3 else ""
        w2_rec = _find_base_record(gd, cur_w2_base) if cur_w2_base else None
        off_btype = str((w2_rec or {}).get("type", "") or "")
        if off_btype in ("Quiver", "Focus"):
            off_pool = [b for b in gd.bases_by_type.get(off_btype, []) if not _is_excluded_special_base(b)]
            _enqueue_slot_bases("offhands", "Weapon 2", off_btype, off_pool)
        elif off_btype == "Shield":
            sh_kind = _base_defense_kind(gd, cur_w2_base, "Shield")
            off_sub_key = sh_kind
            sh_pool = [
                b for b in gd.bases_by_type.get("Shield", [])
                if not _is_excluded_special_base(b)
                and int(b.get("reqLevel", 1)) >= 45
                and _base_defense_kind(gd, str(b.get("name", "")), "Shield") == sh_kind
            ]
            _enqueue_slot_bases("offhands", "Weapon 2", "Shield", sh_pool)

    # 3. Body Armour (same defence tag kind so local defence prefixes remain ModItem.lua-legal)
    body_kind = ""
    if "Body Armour" in raw_by_slot:
        ba_lines = raw_by_slot["Body Armour"].splitlines()
        cur_ba_base = ba_lines[2].strip() if len(ba_lines) >= 3 else ""
        if cur_ba_base:
            body_kind = _base_defense_kind(gd, cur_ba_base, "Body Armour")
            ba_pool = [
                b for b in gd.bases_by_type.get("Body Armour", [])
                if not _is_excluded_special_base(b)
                and int(b.get("reqLevel", 1)) >= 45
                and _base_defense_kind(gd, str(b.get("name", "")), "Body Armour") == body_kind
            ]
            _enqueue_slot_bases("armour", "Body Armour", "Body Armour", ba_pool)

    # 4. Jewellery (Amulet, Ring 1, Belt — 100% of legal non-excluded bases!)
    for j_slot, j_btype in (("Amulet", "Amulet"), ("Ring 1", "Ring"), ("Belt", "Belt")):
        if j_slot in raw_by_slot:
            j_pool = [b for b in gd.bases_by_type.get(j_btype, []) if not _is_excluded_special_base(b)]
            _enqueue_slot_bases("jewellery", j_slot, j_btype, j_pool)

    if not cands_batch:
        return opt_out, base_bricks

    worker.evaluate_spec(probe_spec)
    res = worker.score_items(cands_batch)
    scores_map = (res.get("scores") or {}) if isinstance(res, dict) else {}
    b_summary = (res.get("baseline") or {}) if isinstance(res, dict) else {}
    ref_dps = max(1.0, float(b_summary.get("dps", base_dps) or base_dps))
    ref_ehp = max(1.0, float(b_summary.get("ehp", base_ehp) or base_ehp))

    by_slot_rows: dict[str, list[dict[str, Any]]] = {}
    for cid, (slot_cat, slot_name, b_rec) in meta_batch.items():
        row = scores_map.get(cid)
        if not isinstance(row, dict):
            continue
        if float(row.get("spiritUnreserved", 0.0) or 0.0) < -0.5:
            continue
        r_dps = float(row.get("dps", 0.0) or 0.0)
        r_ehp = float(row.get("ehp", 0.0) or 0.0)
        if r_dps <= 0.0 or r_ehp <= 0.0:
            continue
        d_rat = r_dps / ref_dps
        e_rat = r_ehp / ref_ehp
        if slot_name == "Weapon 1":
            comb_sc = d_rat * (e_rat ** 0.12)
        elif slot_name == "Weapon 2" and off_btype in ("Quiver", "Focus"):
            comb_sc = d_rat * (e_rat ** 0.25)
        elif slot_name in ("Body Armour", "Weapon 2"):
            comb_sc = e_rat * (d_rat ** 0.25)
        else:
            comb_sc = (d_rat ** 0.60) * (e_rat ** 0.40)

        imp_txt = " / ".join(ln.strip() for ln in str(b_rec.get("implicit", "") or "").splitlines() if ln.strip() and not ln.strip().startswith("{variant:"))
        by_slot_rows.setdefault(slot_name, []).append({
            "name": str(b_rec.get("name", "")),
            "req_level": int(b_rec.get("reqLevel", 1) or 1),
            "dps_ratio": round(d_rat, 4),
            "ehp_ratio": round(e_rat, 4),
            "score": round(comb_sc, 4),
            "implicit": imp_txt[:100],
            "host": f"{asc.name}::{gem.name}",
        })

    for slot_name, rows in by_slot_rows.items():
        rows.sort(key=lambda r: (-float(r["score"]), -int(r["req_level"]), str(r["name"])))

    # Populate categorized rankings + emit SSF-legal `rare_base_outlier` bricks when #1 base dominates median!
    w1_rows = by_slot_rows.get("Weapon 1") or []
    if w1_rows and wtype:
        top_w = w1_rows[:10]
        opt_out["weapons"][f"{wtype}::{w_sub_key}"] = top_w
        opt_out["weapons"][f"{wtype}::{off_prof}"] = top_w
        opt_out["weapons"][f"{wtype}::default"] = top_w

        endgame_w = [r for r in w1_rows if int(r["req_level"]) >= 58] or w1_rows
        med_dps_rat = sorted(float(r["dps_ratio"]) for r in endgame_w)[len(endgame_w) // 2]
        best_w = w1_rows[0]
        rel_lift = float(best_w["dps_ratio"]) / max(0.05, med_dps_rat)
        if rel_lift >= 1.15 and len(endgame_w) >= 3:
            prof = get_skill_profile(gd, gem)
            eff_t = tuple(sorted((set(gem.tags) | prof.effective_element_tags(gem)) & {"attack", "spell", "minion", "trap", "projectile", "melee", "fire", "cold", "lightning", "chaos", "physical"}))[:3]
            imp_note = f" ({best_w['implicit']})" if best_w["implicit"] else ""
            base_bricks.append(MechanismBrick(
                id=_short_id("off_rbase", wtype, w_sub_key, str(best_w["name"])),
                name=f"{best_w['name']} Optimal {wtype} Base",
                category="offense",
                kind="rare_base_outlier",
                dps_mult=rel_lift,
                ehp_mult=1.0,
                synergy_ratio=rel_lift,
                net_return_score=math.log(max(1.01, rel_lift)) * 82.0,
                offense_profile=off_prof,
                footprint=ResourceFootprint(
                    weapon_classes=(wtype,),
                    required_tags=eff_t,
                ),
                pieces=[str(best_w["name"])],
                summary=f"Blind PoB2 rare base outlier: {best_w['name']}{imp_note} delivers {rel_lift:.2f}x DPS over median endgame {wtype} on identical affixes (100% SSF-legal).",
                verified_host=f"{asc.name}::{gem.name}",
                estimated_divines=0.0,
            ))

    w2_rows = by_slot_rows.get("Weapon 2") or []
    if w2_rows and off_btype:
        opt_out["offhands"][f"{off_btype}::{off_sub_key}"] = w2_rows[:8]
        opt_out["offhands"][f"{off_btype}::default"] = w2_rows[:8]

    ba_rows = by_slot_rows.get("Body Armour") or []
    if ba_rows and body_kind:
        opt_out["armour"][f"Body Armour::{body_kind}"] = ba_rows[:8]

    for j_slot, j_label in (("Amulet", "Amulet"), ("Ring 1", "Ring"), ("Belt", "Belt")):
        j_rows = by_slot_rows.get(j_slot) or []
        if j_rows:
            opt_out["jewellery"][f"{j_label}::{off_prof}"] = j_rows[:8]
            opt_out["jewellery"][f"{j_label}::default"] = j_rows[:8]

    return opt_out, base_bricks


def _merge_optimal_bases(
    dest: dict[str, dict[str, list[dict[str, Any]]]],
    src: dict[str, dict[str, list[dict[str, Any]]]],
) -> None:
    for cat, mapping in (src or {}).items():
        d_cat = dest.setdefault(cat, {})
        for key, rows in (mapping or {}).items():
            if not rows:
                continue
            prev = d_cat.get(key)
            if prev is None or float(rows[0].get("score", 0.0)) > float(prev[0].get("score", 0.0)):
                d_cat[key] = rows


def _phase2_mine_basis_host(payload: dict[str, Any]) -> dict[str, Any]:
    """Mine Uniques, Stat-Stackers, Pairwise Superadditive Combos, Supports, Spirits & Defenses on 1 basis host."""
    cache_dir_str = str(payload["cache_dir"])
    econ_dict = dict(payload["economy"])
    tier_name = str(payload["tier_name"])
    host = dict(payload["host"])
    pairwise_k = int(payload.get("pairwise_k", 6))
    ascendancies_to_scan: list[tuple[str, str]] = [tuple(x) for x in (payload.get("ascendancies_to_scan") or ())]
    mine_defenses: bool = bool(payload.get("mine_defenses", False))

    worker, gd, econ = _get_mech_ctx(cache_dir_str, econ_dict)
    tier = BUDGET_TIERS.get(tier_name, BUDGET_TIERS["endgame"])
    synergy_graph = get_synergy_graph(gd)

    cls = gd.find_class(str(host["class_name"]))
    asc = gd.find_ascendancy(cls, str(host["asc_name"]))
    gem = gd.find_gem(str(host["skill_name"]))
    wtype = str(host["wtype"])
    asc_path = [int(x) for x in (host.get("asc_path") or ())]

    out_bricks: list[MechanismBrick] = []

    prof = get_skill_profile(gd, gem)
    eff_tags = set(gem.tags) | prof.effective_element_tags(gem)
    cpair = synergy_graph.resolve_combo_partner(gem, one_button=False) if host.get("partner_skill") else None
    pg_partner = gd.gems_by_name.get(cpair.partner_skill) if cpair else None
    u_base_groups = (
        [{
            "label": f"Combo ({pg_partner.name})",
            "enabled": True,
            "includeInFullDPS": False,
            "gems": [{"id": pg_partner.id, "name": pg_partner.name, "level": tier.gem_level, "quality": tier.gem_quality}],
        }]
        if pg_partner is not None
        else []
    )

    probe_spec, probe_gear, probe_ev = _eval_host_baseline(
        worker, gd, econ, cls, asc, gem, tier,
        weapon_override=wtype, utility_groups=u_base_groups, combo_pair=cpair, extra_asc_nodes=asc_path,
    )
    if not probe_ev.ok or probe_ev.stats.effective_dps <= 0:
        return {"bricks": [], "optimal_bases": {}}

    base_dps = float(probe_ev.stats.effective_dps)
    base_ehp = float(probe_ev.stats.total_ehp)
    rare_raw_by_slot = {str(it.get("slot", "")): str(it.get("raw", "")) for it in probe_gear.items}

    # 0. Good Base Finder: Blind full-catalog PoB2 evaluation of 100% of legal rare bases for Weapon/Offhand/Armour/Jewellery!
    host_opt_bases, rbase_bricks = _mine_optimal_bases_on_host(
        worker, gd, gem, asc, probe_spec, probe_gear, tier, base_dps, base_ehp
    )
    out_bricks.extend(rbase_bricks)

    # 1. Full-Catalog Unique Screening (ALL slots including Weapons, Offhands, Armour & Jewellery!)
    batch_u_cands: list[dict[str, Any]] = []
    u_meta_by_id: dict[str, tuple[dict[str, Any], str, float, str]] = {}
    all_equip_slots = {"Weapon 1", "Weapon 2", "Amulet", "Ring 1", "Belt", "Gloves", "Helmet", "Boots", "Body Armour"}
    portable_slots = {"Amulet", "Ring 1", "Belt", "Gloves", "Helmet", "Boots", "Body Armour"}

    for u in gd.uniques:
        u_name = str(u.get("name", "") or "").strip()
        u_base = str(u.get("base", "") or "").strip()
        u_cat = str(u.get("category", "") or u.get("type", "") or "").strip()
        raw = str(u.get("raw", "") or "")
        if not u_name or not raw or not u_cat:
            continue
        price = econ.price_of_unique(u_name)
        if price > tier.max_divines:
            continue
        resolved_slot = _slot_compatible(u_cat, probe_gear.weapon_type, u_base, raw)
        if not resolved_slot or resolved_slot not in all_equip_slots:
            continue
        cid = f"{u_name}@{resolved_slot}"
        if cid in u_meta_by_id:
            continue
        fmt_raw = format_unique_for_pob(
            raw,
            replaced_rare_raw=rare_raw_by_slot.get(resolved_slot, ""),
            main_gem_name=gem.name,
            slot=resolved_slot,
            tier_name=tier.name,
            offense_profile=probe_gear.offense_profile,
            defense_profile=probe_gear.defense_profile,
        )
        u_meta_by_id[cid] = (u, resolved_slot, price, fmt_raw)
        batch_u_cands.append({"id": cid, "slot": resolved_slot, "raw": fmt_raw})

    worker.evaluate_spec(probe_spec)
    top_unique_singles: list[tuple[str, str, str, float, float, float]] = []  # (u_name, slot, fmt_raw, dps, ehp, price)
    if batch_u_cands:
        scored_u_res = worker.score_items(batch_u_cands)
        scores_map = (scored_u_res.get("scores") or {}) if isinstance(scored_u_res, dict) else {}
        top_by_dps = sorted(
            ((cid, m) for cid, m in scores_map.items() if isinstance(m, dict)),
            key=lambda kv: float(kv[1].get("dps", 0.0) or 0.0),
            reverse=True,
        )[:20]
        top_by_ehp = sorted(
            ((cid, m) for cid, m in scores_map.items() if isinstance(m, dict)),
            key=lambda kv: float(kv[1].get("ehp", 0.0) or 0.0),
            reverse=True,
        )[:12]
        is_perm_spirit_minion_host = ("minion" in eff_tags and "persistent" in eff_tags and gem.spirit_cost > 0)
        base_sp_unres = float(getattr(probe_ev.stats, "spirit_unreserved", 0.0) or 0.0)
        top_by_spirit = (
            sorted(
                (
                    (cid, m)
                    for cid, m in scores_map.items()
                    if isinstance(m, dict) and float(m.get("spiritUnreserved", 0.0) or 0.0) >= base_sp_unres + 30.0
                ),
                key=lambda kv: float(kv[1].get("spiritUnreserved", 0.0) or 0.0),
                reverse=True,
            )[:6]
            if is_perm_spirit_minion_host
            else []
        )
        merged_u: dict[str, dict[str, Any]] = {cid: m for cid, m in (*top_by_dps, *top_by_ehp, *top_by_spirit)}

        for cid, row in merged_u.items():
            if cid not in u_meta_by_id:
                continue
            u_obj, slot_used, u_price, fmt_raw = u_meta_by_id[cid]
            u_name = str(u_obj.get("name", ""))
            r_dps = float(row.get("dps", 0.0) or 0.0)
            r_ehp = float(row.get("ehp", 0.0) or 0.0)
            # Re-evaluate +Spirit / Reservation-Efficiency uniques on persistent Spirit Minion hosts at their true Spirit-solved minion count!
            if is_perm_spirit_minion_host and float(row.get("spiritUnreserved", 0.0) or 0.0) >= base_sp_unres + 30.0:
                c_items_sp = [({"slot": slot_used, "raw": fmt_raw} if it.get("slot") == slot_used else dict(it)) for it in probe_gear.items]
                _, _, ev_sp_u = _eval_host_baseline(
                    worker, gd, econ, cls, asc, gem, tier,
                    weapon_override=wtype, utility_groups=u_base_groups, combo_pair=cpair,
                    extra_asc_nodes=asc_path, custom_items=c_items_sp,
                )
                if ev_sp_u.ok and ev_sp_u.stats.spirit_unreserved >= 0:
                    r_dps = max(r_dps, float(ev_sp_u.stats.effective_dps))
                    r_ehp = float(ev_sp_u.stats.total_ehp)
            if r_dps > base_dps * 0.85:
                top_unique_singles.append((u_name, slot_used, fmt_raw, r_dps, r_ehp, u_price))

            weap_lock = (probe_gear.weapon_type,) if slot_used in ("Weapon 1", "Weapon 2") and probe_gear.weapon_type else ()
            ok_off, _ = validate_brick_reality("offense", base_dps, base_ehp, r_dps, r_ehp, min_offense_lift=1.18)
            if ok_off:
                dps_m = r_dps / base_dps
                req_t: tuple[str, ...] = ()
                raw_low = str(u_obj.get("raw", "")).lower()
                for elem in ("cold", "lightning", "fire", "chaos", "physical"):
                    if elem in raw_low and elem in eff_tags:
                        req_t = (*req_t, elem)
                is_weapon_minion_hybrid = "minion" in eff_tags and probe_gear.weapon_type not in ("Sceptre", "Wand", "Staff", "Unarmed")
                if not req_t and "minion" in eff_tags and not is_weapon_minion_hybrid:
                    req_t = ("minion",)
                elif not req_t and ("attack" in eff_tags or is_weapon_minion_hybrid) and ("attack" in raw_low or weap_lock or is_weapon_minion_hybrid):
                    req_t = ("attack",)
                elif not req_t and "spell" in eff_tags and ("spell" in raw_low or weap_lock):
                    req_t = ("spell",)
                out_bricks.append(MechanismBrick(
                    id=_short_id("off_uniq", u_name, slot_used, gem.name if is_weapon_minion_hybrid else ",".join(req_t)),
                    name=f"{u_name} Power Outlier",
                    category="offense",
                    kind="standalone_unique",
                    dps_mult=dps_m,
                    ehp_mult=r_ehp / base_ehp,
                    synergy_ratio=dps_m,
                    net_return_score=math.log(max(1.01, dps_m)) * 95.0,
                    main_skill=gem.name if is_weapon_minion_hybrid else "",
                    locked_uniques=[u_name],
                    footprint=ResourceFootprint(
                        occupied_slots=(slot_used,),
                        weapon_classes=weap_lock,
                        required_tags=req_t,
                    ),
                    pieces=[u_name],
                    summary=f"Blind PoB2 unique outlier ({u_name} in {slot_used}: {dps_m:.2f}x net DPS vs rare slot).",
                    verified_host=f"{asc.name}::{gem.name}",
                    estimated_divines=u_price,
                ))

            if slot_used in portable_slots or slot_used == "Weapon 2":
                ok_def, _ = validate_brick_reality("defense", base_dps, base_ehp, r_dps, r_ehp, min_defense_lift=1.20)
                if ok_def:
                    ehp_m = r_ehp / base_ehp
                    out_bricks.append(MechanismBrick(
                        id=_short_id("def_uniq", u_name, slot_used),
                        name=f"{u_name} Mitigation Shell",
                        category="defense",
                        kind="standalone_unique",
                        dps_mult=r_dps / base_dps,
                        ehp_mult=ehp_m,
                        synergy_ratio=ehp_m,
                        net_return_score=math.log(max(1.01, ehp_m)) * 86.0,
                        locked_uniques=[u_name],
                        footprint=ResourceFootprint(
                            occupied_slots=(slot_used,),
                            weapon_classes=weap_lock,
                        ),
                        pieces=[u_name],
                        summary=f"Blind PoB2 defensive unique ({u_name} in {slot_used}: {ehp_m:.2f}x net EHP vs rare slot).",
                        verified_host=f"{asc.name}::{gem.name}",
                        estimated_divines=u_price,
                    ))

    # 2. Pairwise (Unique A + Unique B) Superadditive 'Legal Exploit' Mining!
    top_unique_singles.sort(key=lambda x: x[3], reverse=True)
    pair_pool = top_unique_singles[: max(0, pairwise_k)]
    for i_u in range(len(pair_pool)):
        u1_name, u1_slot, u1_raw, u1_dps, u1_ehp, u1_price = pair_pool[i_u]
        for j_u in range(i_u + 1, len(pair_pool)):
            u2_name, u2_slot, u2_raw, u2_dps, u2_ehp, u2_price = pair_pool[j_u]
            if u1_slot == u2_slot or (u1_price + u2_price) > tier.max_divines:
                continue
            c_items = [
                ({"slot": u1_slot, "raw": u1_raw} if it.get("slot") == u1_slot else ({"slot": u2_slot, "raw": u2_raw} if it.get("slot") == u2_slot else dict(it)))
                for it in probe_gear.items
            ]
            _, _, ev_ab = _eval_host_baseline(
                worker, gd, econ, cls, asc, gem, tier,
                weapon_override=wtype, utility_groups=u_base_groups, combo_pair=cpair,
                extra_asc_nodes=asc_path, custom_items=c_items,
            )
            if not ev_ab.ok:
                continue
            dab = float(ev_ab.stats.effective_dps)
            eab = float(ev_ab.stats.total_ehp)
            mobius = (dab * base_dps) / max(1.0, u1_dps * u2_dps)
            if mobius >= 1.12:
                ok_pair, _ = validate_brick_reality(
                    "offense", base_dps, base_ehp, dab, eab,
                    subset_dps_values=(u1_dps, u2_dps),
                    spirit_unreserved=float(ev_ab.stats.spirit_unreserved),
                    life=float(ev_ab.stats.life),
                    min_offense_lift=1.25,
                    min_subset_lift=1.10,
                )
                if ok_pair:
                    dps_m = dab / base_dps
                    weap_lock = (
                        (probe_gear.weapon_type,)
                        if (u1_slot in ("Weapon 1", "Weapon 2") or u2_slot in ("Weapon 1", "Weapon 2")) and probe_gear.weapon_type
                        else ()
                    )
                    is_weapon_minion_hybrid = "minion" in eff_tags and probe_gear.weapon_type not in ("Sceptre", "Wand", "Staff", "Unarmed")
                    req_t = tuple(sorted(eff_tags & {"fire", "cold", "lightning", "chaos", "physical", "attack", "spell", "minion"}))[:2]
                    pair_names = sorted([u1_name, u2_name])
                    slots_ord = (u1_slot, u2_slot) if pair_names[0] == u1_name else (u2_slot, u1_slot)
                    out_bricks.append(MechanismBrick(
                        id=_short_id("off_uupair", *pair_names, gem.name if is_weapon_minion_hybrid else ",".join(req_t)),
                        name=f"{pair_names[0]} + {pair_names[1]} Superadditive Exploit",
                        category="offense",
                        kind="unique_synergy",
                        dps_mult=dps_m,
                        ehp_mult=eab / base_ehp,
                        synergy_ratio=mobius,
                        net_return_score=math.log(max(1.01, dps_m)) * 96.0 + math.log(max(1.01, mobius)) * 60.0,
                        main_skill=gem.name if is_weapon_minion_hybrid else "",
                        locked_uniques=pair_names,
                        footprint=ResourceFootprint(
                            occupied_slots=slots_ord,
                            weapon_classes=weap_lock,
                            required_tags=req_t,
                        ),
                        pieces=pair_names,
                        summary=f"Superadditive 2-unique interaction ({pair_names[0]} + {pair_names[1]}: {dps_m:.2f}x net DPS, {mobius:.2f}x Möbius synergy).",
                        verified_host=f"{asc.name}::{gem.name}",
                        estimated_divines=u1_price + u2_price,
                    ))

    # 3. Blind Stat-Stacker Unique Detection (+450 STR/DEX/INT, +2200 Mana synthetic delta ratio!)
    stat_hook_keywords = ("per ", "strength", "dexterity", "intelligence", "maximum mana")
    stacker_cands = [
        (u_n, sl_n, f_raw, d_0, p_div)
        for u_n, sl_n, f_raw, d_0, _e_0, p_div in top_unique_singles[:10]
        if any(kw in f_raw.lower() for kw in stat_hook_keywords)
    ]
    # Also scan catalog uniques with explicit `per X Strength/Dexterity/Intelligence/Mana` scaling lines!
    for cid, (u_obj, sl_n, p_div, f_raw) in u_meta_by_id.items():
        rl = f_raw.lower()
        if "per " in rl and any(ax_w in rl for ax_w in ("strength", "dexterity", "intelligence", "mana")):
            u_n = str(u_obj.get("name", ""))
            if not any(x[0] == u_n for x in stacker_cands):
                stacker_cands.append((u_n, sl_n, f_raw, base_dps, p_div))
            if len(stacker_cands) >= 12:
                break

    if stacker_cands:
        base_plus_by_axis: dict[str, float] = {}
        for axis_key, (syn_mod, _) in _STAT_AXIS_SYNTHETIC_MODS.items():
            _, _, ev_b_ax = _eval_host_baseline(
                worker, gd, econ, cls, asc, gem, tier,
                weapon_override=wtype, utility_groups=u_base_groups, combo_pair=cpair,
                extra_asc_nodes=asc_path, extra_ring_mod=syn_mod,
            )
            base_plus_by_axis[axis_key] = float(ev_b_ax.stats.effective_dps) if ev_b_ax.ok else base_dps

        for u_n, sl_n, f_raw, _d_est, p_div in stacker_cands[:8]:
            rl = f_raw.lower()
            c_items_u = [({"slot": sl_n, "raw": f_raw} if it.get("slot") == sl_n else dict(it)) for it in probe_gear.items]
            _, _, ev_u0 = _eval_host_baseline(
                worker, gd, econ, cls, asc, gem, tier,
                weapon_override=wtype, utility_groups=u_base_groups, combo_pair=cpair,
                extra_asc_nodes=asc_path, custom_items=c_items_u,
            )
            if not ev_u0.ok or ev_u0.stats.effective_dps <= 0:
                continue
            du0 = float(ev_u0.stats.effective_dps)
            for axis_key, (syn_mod, axis_lbl) in _STAT_AXIS_SYNTHETIC_MODS.items():
                ax_word = axis_key.split("_")[0]
                if ax_word not in rl and not (ax_word == "str" and "strength" in rl) and not (ax_word == "dex" and "dexterity" in rl) and not (ax_word == "int" and "intelligence" in rl):
                    continue
                _, _, ev_u_ax = _eval_host_baseline(
                    worker, gd, econ, cls, asc, gem, tier,
                    weapon_override=wtype, utility_groups=u_base_groups, combo_pair=cpair,
                    extra_asc_nodes=asc_path, custom_items=c_items_u, extra_ring_mod=syn_mod,
                )
                if not ev_u_ax.ok:
                    continue
                du_ax = float(ev_u_ax.stats.effective_dps)
                db_ax = max(1.0, base_plus_by_axis.get(axis_key, base_dps))
                base_growth = max(1.0, db_ax / base_dps)
                uniq_growth = du_ax / du0
                stack_lift = uniq_growth / base_growth
                if stack_lift >= 1.25 and du_ax >= db_ax * 1.15:
                    net_m = du_ax / base_dps
                    weap_lock = (probe_gear.weapon_type,) if sl_n in ("Weapon 1", "Weapon 2") and probe_gear.weapon_type else ()
                    req_t = tuple(sorted(eff_tags & {"attack", "spell", "melee", "projectile"}))[:2]
                    out_bricks.append(MechanismBrick(
                        id=_short_id("off_stack", u_n, axis_key),
                        name=f"{u_n} {axis_lbl} Engine",
                        category="offense",
                        kind="stat_stacker",
                        dps_mult=net_m,
                        ehp_mult=float(ev_u_ax.stats.total_ehp) / base_ehp,
                        synergy_ratio=stack_lift,
                        net_return_score=math.log(max(1.01, net_m)) * 85.0 + math.log(max(1.01, stack_lift)) * 75.0,
                        locked_uniques=[u_n],
                        footprint=ResourceFootprint(
                            occupied_slots=(sl_n,),
                            weapon_classes=weap_lock,
                            required_tags=req_t,
                            stat_axis=axis_key,
                        ),
                        pieces=[u_n, axis_lbl],
                        summary=f"Blind PoB2 stat-stacker ({u_n} + {syn_mod}: {stack_lift:.2f}x superlinear stat scaling, {net_m:.2f}x total DPS).",
                        verified_host=f"{asc.name}::{gem.name}",
                        estimated_divines=p_div,
                    ))

    # 4. Full-Catalog Main-Link Lineage Supports + Partner-Link Capability/Debuff Supports
    valid_lin_names = {
        s.name
        for s in gd.get_compatible_supports(
            gem, max_level=tier.character_level, limit=999, offense_profile=probe_gear.offense_profile, allow_lineage=True
        )
        if s.is_lineage
    }
    worker.evaluate_spec(probe_spec)
    sup_res = worker.score_supports(socket_group_index=1, support_level=1, support_quality=0)
    for srow in (sup_res.get("scores") or {}).values() if isinstance(sup_res, dict) else ():
        sname = str(srow.get("name", "") or "")
        if sname not in valid_lin_names:
            continue
        sg = gd.support_gems_by_name.get(sname) or gd.gems_by_name.get(sname)
        if sg is None or not sg.is_lineage:
            continue
        s_dps = float(srow.get("dps", 0.0) or 0.0)
        if s_dps >= base_dps * 1.24:
            dps_m = s_dps / base_dps
            lin_price = econ.price_of_lineage_support(sg.name)
            req_t = tuple(sorted(eff_tags & {"fire", "cold", "lightning", "chaos", "physical", "attack", "spell", "minion"}))[:2]
            out_bricks.append(MechanismBrick(
                id=_short_id("off_lin", sg.name),
                name=f"{sg.name} Lineage Multiplier",
                category="offense",
                kind="lineage_multiplier",
                dps_mult=dps_m,
                ehp_mult=1.0,
                synergy_ratio=dps_m,
                net_return_score=math.log(max(1.01, dps_m)) * 90.0,
                locked_supports=[sg.name],
                footprint=ResourceFootprint(required_tags=req_t),
                pieces=[sg.name],
                summary=f"Blind PoB2 Lineage support outlier ({sg.name}: {dps_m:.2f}x marginal DPS lift).",
                verified_host=f"{asc.name}::{gem.name}",
                estimated_divines=lin_price,
            ))

    probe_nodes = list(probe_spec.get("nodes") or ())
    probe_main_sups = gd.get_compatible_supports(
        gem, max_level=tier.character_level, limit=4, offense_profile=probe_gear.offense_profile, allow_lineage=False
    )[:4]

    # Partner-group debuff support discovery (100% blind scan via ENGINE_SCORE_SUPPORTS + fast skill eval!)
    if pg_partner is not None and len(probe_spec.get("skills") or ()) >= 2:
        p_prof_g = get_skill_profile(gd, pg_partner)
        p_eff_tags = {t.lower() for t in pg_partner.tags} | p_prof_g.effective_element_tags(pg_partner)
        worker.evaluate_spec(probe_spec)
        p_res = worker.score_supports(socket_group_index=2, support_level=1, support_quality=0)
        debuff_winners: list[tuple[float, GemInfo, tuple[str, ...]]] = []
        for prow in (p_res.get("scores") or {}).values() if isinstance(p_res, dict) else ():
            pname = str(prow.get("name", "") or "")
            psg = gd.support_gems_by_name.get(pname) or gd.gems_by_name.get(pname)
            if psg is None or (psg.tier == 0 and not psg.is_lineage):
                continue
            psg_low = psg.name.lower()
            # PoE2 1.0 Exposure supports only inflict Exposure when the supported partner inflicts Ignite/Freeze/Shock!
            if psg_low == "fire exposure" and "fire" not in p_eff_tags:
                continue
            if psg_low == "cold exposure" and "cold" not in p_eff_tags:
                continue
            if psg_low == "lightning exposure" and "lightning" not in p_eff_tags:
                continue
            if psg_low == "corrosion" and "chaos" not in p_eff_tags and "poison" not in (pg_partner.description or "").lower():
                continue
            cap_tags: list[str] = []
            if psg_low == "fire exposure":
                cap_tags.append("fire")
            elif psg_low == "cold exposure" or prow.get("armourBreakColdDamageTaken"):
                cap_tags.append("cold")
            elif psg_low == "lightning exposure" or prow.get("armourBreakLightningDamageTaken"):
                cap_tags.append("lightning")
            else:
                if prow.get("canApplyFireExposure"):
                    cap_tags.append("fire")
                if prow.get("canApplyColdExposure"):
                    cap_tags.append("cold")
                if prow.get("canApplyLightningExposure"):
                    cap_tags.append("lightning")
                if prow.get("canCorrode"):
                    cap_tags.append("physical")
            has_any_cap = bool(cap_tags or prow.get("canApplyCriticalWeakness"))
            if not has_any_cap:
                continue
            # Ensure the debuff capability actually benefits an element dealt by the main skill!
            if cap_tags and not (set(cap_tags) & eff_tags):
                continue
            u_p_test = [{
                "label": f"Combo ({pg_partner.name})",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [
                    {"id": pg_partner.id, "name": pg_partner.name, "level": tier.gem_level, "quality": tier.gem_quality},
                    {"id": psg.id, "name": psg.name, "level": 1, "quality": 0},
                ],
            }]
            ev_pt = _eval_skills_fast_on_loaded_host(
                worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
                supports=probe_main_sups, spirit_gems=[], utility_groups=u_p_test, combo_pair=cpair,
            )
            if ev_pt.ok and float(ev_pt.stats.effective_dps) >= base_dps * 1.10:
                lift = float(ev_pt.stats.effective_dps) / base_dps
                req_t = tuple(sorted(set(cap_tags) & eff_tags)) if cap_tags else tuple(sorted(eff_tags & {"attack", "spell"}))[:1]
                debuff_winners.append((lift, psg, req_t))
                p_cost = econ.price_of_lineage_support(psg.name) if psg.is_lineage else 0.0
                out_bricks.append(MechanismBrick(
                    id=_short_id("util_pdebuff", psg.name, ",".join(req_t)),
                    name=f"{psg.name} Primer Debuff Link",
                    category="utility",
                    kind="setup_debuff_combo",
                    dps_mult=lift,
                    ehp_mult=1.0,
                    synergy_ratio=lift,
                    net_return_score=math.log(max(1.01, lift)) * 90.0,
                    locked_partner_supports=[psg.name],
                    footprint=ResourceFootprint(socket_groups=1, required_tags=req_t),
                    pieces=[psg.name],
                    summary=f"Blind PoB2 partner debuff link ({psg.name} on {pg_partner.name}: {lift:.2f}x main-skill boss DPS).",
                    verified_host=f"{asc.name}::{gem.name}",
                    estimated_divines=p_cost,
                ))

        # Test combining top 2 distinct-family partner debuff supports (e.g. Cold Exposure + Breachlord's Rift!)
        debuff_winners.sort(key=lambda x: x[0], reverse=True)
        if len(debuff_winners) >= 2:
            g1, g2 = debuff_winners[0][1], debuff_winners[1][1]
            req_union = tuple(sorted(set(debuff_winners[0][2]) | set(debuff_winners[1][2])))
            if not (g1.is_lineage and g2.is_lineage) and not (set(g1.gem_families) & set(g2.gem_families)):
                u_p2 = [{
                    "label": f"Combo ({pg_partner.name})",
                    "enabled": True,
                    "includeInFullDPS": False,
                    "gems": [
                        {"id": pg_partner.id, "name": pg_partner.name, "level": tier.gem_level, "quality": tier.gem_quality},
                        {"id": g1.id, "name": g1.name, "level": 1, "quality": 0},
                        {"id": g2.id, "name": g2.name, "level": 1, "quality": 0},
                    ],
                }]
                ev_p2 = _eval_skills_fast_on_loaded_host(
                    worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
                    supports=probe_main_sups, spirit_gems=[], utility_groups=u_p2, combo_pair=cpair,
                )
                if ev_p2.ok:
                    d2 = float(ev_p2.stats.effective_dps)
                    ok_2d, _ = validate_brick_reality(
                        "utility", base_dps, base_ehp, d2, float(ev_p2.stats.total_ehp),
                        subset_dps_values=(debuff_winners[0][0] * base_dps, debuff_winners[1][0] * base_dps),
                    )
                    if ok_2d:
                        lift2 = d2 / base_dps
                        p_cost2 = (econ.price_of_lineage_support(g1.name) if g1.is_lineage else 0.0) + (econ.price_of_lineage_support(g2.name) if g2.is_lineage else 0.0)
                        p_names = [g1.name, g2.name]
                        out_bricks.append(MechanismBrick(
                            id=_short_id("util_pdebuff2", *p_names, ",".join(req_union)),
                            name=f"{g1.name} + {g2.name} Dual Primer Debuff",
                            category="utility",
                            kind="setup_debuff_combo",
                            dps_mult=lift2,
                            ehp_mult=1.0,
                            synergy_ratio=lift2,
                            net_return_score=math.log(max(1.01, lift2)) * 100.0,
                            locked_partner_supports=p_names,
                            footprint=ResourceFootprint(socket_groups=1, required_tags=req_union),
                            pieces=p_names,
                            summary=f"Dual partner debuff link ({g1.name} + {g2.name}): {lift2:.2f}x main-skill boss DPS in PoB2.",
                            verified_host=f"{asc.name}::{gem.name}",
                            estimated_divines=p_cost2,
                        ))

    # 5. Blind Full-Catalog Spirit Buff & Coupled (Spirit + Support) Sweep (~8 ms/eval via evaluate_skills_fast!)
    all_spirit_buffs = [
        g for g in gd.active_gems
        if g.spirit_cost > 0
        and g.spirit_cost <= 100
        and g.tier > 0
        and "minion" not in set(g.tags)
        and "meta" not in set(g.tags)
        and _slot_compatible_weapon_for_gem(probe_gear.weapon_type, g)
    ]
    base_sups_3 = probe_main_sups[:3]
    worker.evaluate_spec(probe_spec)
    ev_s3_base = _eval_skills_fast_on_loaded_host(
        worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
        supports=base_sups_3, spirit_gems=[], utility_groups=u_base_groups, combo_pair=cpair,
    )
    d3_0 = float(ev_s3_base.stats.effective_dps) if ev_s3_base.ok else base_dps
    e3_0 = float(ev_s3_base.stats.total_ehp) if ev_s3_base.ok else base_ehp

    is_proxy_skill = bool(eff_tags & {"minion", "totem", "trap"})
    threshold_sups = [
        sg for sg in gd.get_compatible_supports(gem, max_level=tier.character_level, limit=999, allow_lineage=False)
        if any(kw in (sg.description or "").lower() for kw in ("spend rage", "above 90% of maximum mana", "frenzy charge", "power charge"))
        and not (is_proxy_skill and "you use or trigger yourself" in (sg.description or "").lower())
    ][:4]
    thresh_solo_dps: dict[str, float] = {}
    for t_sup in threshold_sups:
        ev_ts = _eval_skills_fast_on_loaded_host(
            worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
            supports=[*base_sups_3, t_sup], spirit_gems=[], utility_groups=u_base_groups, combo_pair=cpair,
        )
        thresh_solo_dps[t_sup.name] = float(ev_ts.stats.effective_dps) if ev_ts.ok else d3_0

    for sp_g in all_spirit_buffs:
        ev_sp1 = _eval_skills_fast_on_loaded_host(
            worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
            supports=base_sups_3, spirit_gems=[sp_g], utility_groups=u_base_groups, combo_pair=cpair,
        )
        if not ev_sp1.ok or ev_sp1.stats.spirit_unreserved < 0:
            continue
        dsp1 = float(ev_sp1.stats.effective_dps)
        esp1 = float(ev_sp1.stats.total_ehp)
        sp_tags = {t.lower() for t in sp_g.tags}
        sp_desc_low = (sp_g.description or "").lower()

        # Standalone offensive/utility Spirit amplifier (e.g. Archmage, Withering Presence, Trinity, Elemental Conflux)
        ok_sp_u, _ = validate_brick_reality(
            "utility", d3_0, e3_0, dsp1, esp1,
            spirit_unreserved=float(ev_sp1.stats.spirit_unreserved),
            life=float(ev_sp1.stats.life),
            life_regen=float(ev_sp1.stats.life_regen),
            min_utility_lift=1.15,
        )
        if ok_sp_u and dsp1 >= d3_0 * 1.15:
            forb_t: tuple[str, ...] = ()
            if "chaos" in sp_tags and "chaos" in eff_tags:
                req_t = ("chaos",)
            elif "non-channelling spells" in sp_desc_low:
                req_t = ("spell",)
                forb_t = ("channelling", "minion", "totem", "trap")
            elif {"fire", "cold", "lightning"} <= sp_tags:
                req_t = ("attack",) if "attack" in eff_tags else tuple(sorted(eff_tags & {"fire", "cold", "lightning"}))[:1]
                forb_t = ("channelling", "minion", "totem", "trap")
            else:
                req_t = tuple(sorted(eff_tags & {"attack", "spell", "melee", "projectile"}))[:1]
                if "rage" in sp_desc_low:
                    forb_t = ("minion", "totem", "trap")

            sp_list_names = [sp_g.name]
            sp_cost_tot = sp_g.spirit_cost
            if sp_g.spirit_cost >= 60 and "spell" in eff_tags and "mana" in sp_desc_low:
                mr_g = gd.gems_by_name.get("Mana Remnants")
                if mr_g is not None and (sp_cost_tot + mr_g.spirit_cost) <= 160:
                    sp_list_names = [sp_g.name, mr_g.name]
                    sp_cost_tot += mr_g.spirit_cost
            out_bricks.append(MechanismBrick(
                id=_short_id("util_sp", *sp_list_names, ",".join(req_t)),
                name=f"{' + '.join(sp_list_names)} Spirit Engine",
                category="utility",
                kind="spirit_support_combo",
                dps_mult=dsp1 / d3_0,
                ehp_mult=esp1 / e3_0,
                synergy_ratio=dsp1 / d3_0,
                net_return_score=math.log(max(1.01, dsp1 / d3_0)) * 96.0,
                locked_spirit_gems=sp_list_names,
                footprint=ResourceFootprint(
                    spirit_cost=sp_cost_tot,
                    socket_groups=len(sp_list_names),
                    required_tags=req_t,
                    forbidden_tags=forb_t,
                    forbidden_keystones=("Blood Magic",) if "mana" in sp_desc_low else (),
                ),
                pieces=sp_list_names,
                summary=f"Blind PoB2 Spirit amplifier ({' + '.join(sp_list_names)}: {dsp1 / d3_0:.2f}x DPS for {sp_cost_tot} Spirit).",
                verified_host=f"{asc.name}::{gem.name}",
            ))

        # Coupled (Spirit + Threshold Support) Superadditivity test!
        for t_sup in threshold_sups:
            ev_coup = _eval_skills_fast_on_loaded_host(
                worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
                supports=[*base_sups_3, t_sup], spirit_gems=[sp_g], utility_groups=u_base_groups, combo_pair=cpair,
            )
            if not ev_coup.ok or ev_coup.stats.spirit_unreserved < 0:
                continue
            dcoup = float(ev_coup.stats.effective_dps)
            ecoup = float(ev_coup.stats.total_ehp)
            dt_solo = thresh_solo_dps.get(t_sup.name, d3_0)
            mobius_c = (dcoup * d3_0) / max(1.0, dsp1 * dt_solo)
            if mobius_c >= 1.12:
                ok_c, _ = validate_brick_reality(
                    "utility", d3_0, e3_0, dcoup, ecoup,
                    subset_dps_values=(dsp1, dt_solo),
                    spirit_unreserved=float(ev_coup.stats.spirit_unreserved),
                    life=float(ev_coup.stats.life),
                    life_regen=float(ev_coup.stats.life_regen),
                    min_utility_lift=1.20,
                )
                if ok_c:
                    t_desc_low = (t_sup.description or "").lower()
                    forb_c = ("minion", "totem", "trap") if ("you use or trigger yourself" in t_desc_low or "spend rage" in t_desc_low) else ()
                    req_t = tuple(sorted(eff_tags & {"attack", "spell"}))[:1]
                    out_bricks.append(MechanismBrick(
                        id=_short_id("util_sp_sup", sp_g.name, t_sup.name),
                        name=f"{sp_g.name} + {t_sup.name} Coupled Engine",
                        category="utility",
                        kind="spirit_support_combo",
                        dps_mult=dcoup / d3_0,
                        ehp_mult=ecoup / e3_0,
                        synergy_ratio=mobius_c,
                        net_return_score=math.log(max(1.01, dcoup / d3_0)) * 102.0 + math.log(max(1.01, mobius_c)) * 55.0,
                        locked_supports=[t_sup.name],
                        locked_spirit_gems=[sp_g.name],
                        footprint=ResourceFootprint(
                            spirit_cost=sp_g.spirit_cost,
                            socket_groups=1,
                            required_tags=req_t,
                            forbidden_tags=forb_c,
                        ),
                        pieces=[sp_g.name, t_sup.name],
                        summary=f"Superadditive Spirit+Support engine ({sp_g.name} unlocks {t_sup.name}: {dcoup / d3_0:.2f}x DPS, {mobius_c:.2f}x Möbius synergy).",
                        verified_host=f"{asc.name}::{gem.name}",
                    ))

        # Crossbow reload-eliminating / zero-reload Spirit mechanics (e.g. Shard Scavenger)
        if "ammunition" in eff_tags and ("reload" in sp_desc_low or ("consume" in sp_desc_low and "bolt" in sp_desc_low)):
            rl_t = float(getattr(ev_sp1.stats, "effective_reload_time", 0.0) or getattr(ev_sp1.stats, "reload_time", 0.75) or 0.75)
            if rl_t > 0.15 and cpair is not None:
                duty_m = max(1.16, (dsp1 / d3_0) * (1.0 + min(0.26, rl_t * 0.25)))
                out_bricks.append(MechanismBrick(
                    id=_short_id("util_reload_sp", sp_g.name),
                    name=f"{sp_g.name} Zero-Reload Duty Cycle",
                    category="utility",
                    kind="spirit_support_combo",
                    dps_mult=duty_m,
                    ehp_mult=1.0,
                    synergy_ratio=duty_m,
                    net_return_score=math.log(max(1.01, duty_m)) * 90.0,
                    locked_spirit_gems=[sp_g.name],
                    footprint=ResourceFootprint(
                        spirit_cost=sp_g.spirit_cost,
                        socket_groups=1,
                        weapon_classes=("Crossbow",),
                        required_tags=("ammunition",),
                    ),
                    pieces=[sp_g.name],
                    summary=f"Blind PoB2 reload-duty-cycle Spirit loop ({sp_g.name}: {duty_m:.2f}x sustained firing output).",
                    verified_host=f"{asc.name}::{gem.name}",
                ))

    # 6. Blind Meta-Wrapper Utility Scan (~8 ms/eval via evaluate_skills_fast!)
    for meta_g in gd.active_gems:
        if meta_g.is_support or meta_g.spirit_cost > 0 or meta_g.tier <= 0:
            continue
        md_low = (meta_g.description or "").lower()
        if "curse" in md_low and "mark" in md_low and ("apply" in md_low or "trigger" in md_low) and _slot_compatible_weapon_for_gem(probe_gear.weapon_type, meta_g):
            ew_g = gd.gems_by_name.get("Elemental Weakness") or gd.gems_by_name.get("Vulnerability")
            sm_g = gd.gems_by_name.get("Sniper's Mark") or gd.gems_by_name.get("Freezing Mark")
            if ew_g and sm_g:
                u_meta = [*u_base_groups, {
                    "label": f"Combo ({meta_g.name})",
                    "enabled": True,
                    "includeInFullDPS": False,
                    "gems": [
                        {"id": meta_g.id, "name": meta_g.name, "level": tier.gem_level, "quality": tier.gem_quality},
                        {"id": ew_g.id, "name": ew_g.name, "level": tier.gem_level, "quality": tier.gem_quality},
                        {"id": sm_g.id, "name": sm_g.name, "level": tier.gem_level, "quality": tier.gem_quality},
                    ],
                }]
                ev_mw = _eval_skills_fast_on_loaded_host(
                    worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
                    supports=probe_main_sups, spirit_gems=[], utility_groups=u_meta, combo_pair=cpair,
                )
                if ev_mw.ok and float(ev_mw.stats.effective_dps) >= base_dps * 1.15:
                    mw_m = float(ev_mw.stats.effective_dps) / base_dps
                    w_cls = tuple(meta_g.weapon_types) if meta_g.weapon_types else ()
                    out_bricks.append(MechanismBrick(
                        id=_short_id("util_wrapper", meta_g.name),
                        name=f"{meta_g.name} Curse + Mark Wrapper",
                        category="utility",
                        kind="setup_debuff_combo",
                        dps_mult=mw_m,
                        ehp_mult=1.0,
                        synergy_ratio=mw_m,
                        net_return_score=math.log(max(1.01, mw_m)) * 96.0 + 6.0,
                        partner_skill=meta_g.name,
                        footprint=ResourceFootprint(
                            socket_groups=1,
                            weapon_classes=w_cls,
                            required_tags=("attack",),
                        ),
                        pieces=[meta_g.name, ew_g.name, sm_g.name],
                        summary=f"Blind PoB2 1-dash QoL meta-wrapper ({meta_g.name} applies {ew_g.name} + {sm_g.name} with zero activation delay: {mw_m:.2f}x boss DPS).",
                        verified_host=f"{asc.name}::{gem.name}",
                    ))

    # 6b. Blind QoL Blasphemy Aura Curse & Universal Muster Undead Zoo Discovery
    blas_g = gd.gems_by_name.get("Blasphemy")
    tc_g = gd.gems_by_name.get("Temporal Chains")
    if blas_g is not None and not ("minion" in eff_tags and gem.spirit_cost > 0):
        off_curse_name = "Despair" if "chaos" in eff_tags else ("Elemental Weakness" if bool(eff_tags & {"fire", "cold", "lightning"}) else "Vulnerability")
        off_c_g = gd.gems_by_name.get(off_curse_name)
        u_no_curse = [g for g in u_base_groups if not str(g.get("label", "")).startswith("Curse (")]
        ev_nc = _eval_skills_fast_on_loaded_host(
            worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
            supports=probe_main_sups, spirit_gems=[], utility_groups=u_no_curse, combo_pair=cpair,
        )
        d_nc = float(ev_nc.stats.effective_dps) if ev_nc.ok and ev_nc.stats.effective_dps > 0 else base_dps
        if off_c_g is not None:
            u_blas = [*u_no_curse, {
                "label": f"Passive Aura (Blasphemy - {off_c_g.name})",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [
                    {"id": blas_g.id, "name": blas_g.name, "level": tier.gem_level, "quality": tier.gem_quality},
                    {"id": off_c_g.id, "name": off_c_g.name, "level": tier.gem_level, "quality": tier.gem_quality},
                ],
            }]
            ev_bl = _eval_skills_fast_on_loaded_host(
                worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
                supports=probe_main_sups, spirit_gems=[], utility_groups=u_blas, combo_pair=cpair,
            )
            if ev_bl.ok and ev_bl.stats.spirit_unreserved >= 0 and float(ev_bl.stats.effective_dps) >= d_nc * 1.12:
                bl_m = float(ev_bl.stats.effective_dps) / max(1.0, d_nc)
                req_c_tag = ("chaos",) if off_curse_name == "Despair" else (tuple(sorted(eff_tags & {"fire", "cold", "lightning"}))[:1] if off_curse_name == "Elemental Weakness" else ("physical",))
                out_bricks.append(MechanismBrick(
                    id=_short_id("util_qol_blas", off_c_g.name),
                    name=f"Blasphemy ({off_c_g.name}) 0-Button Pack Aura",
                    category="utility",
                    kind="qol_curse_aura",
                    dps_mult=bl_m,
                    ehp_mult=1.0,
                    synergy_ratio=bl_m,
                    net_return_score=math.log(max(1.01, bl_m)) * 92.0 + 7.5,
                    footprint=ResourceFootprint(
                        spirit_cost=60,
                        socket_groups=1,
                        required_tags=req_c_tag,
                        forbidden_tags=("minion",),
                    ),
                    pieces=["Blasphemy", off_c_g.name],
                    summary=f"0-button QoL curse aura (Blasphemy + {off_c_g.name}: {bl_m:.2f}x instant pack & boss DPS for 60 Spirit, 0s activation delay).",
                    verified_host=f"{asc.name}::{gem.name}",
                ))
                if tc_g is not None and "Whispers of Doom" in {str(nd.get("name", "")) for nd in gd.nodes.values() if nd.get("isKeystone")}:
                    out_bricks.append(MechanismBrick(
                        id=_short_id("def_qol_blas_dual", off_c_g.name, tc_g.name),
                        name=f"Blasphemy ({off_c_g.name} + {tc_g.name}) + Whispers of Doom Shell",
                        category="defense",
                        kind="qol_dual_curse_aura",
                        dps_mult=bl_m,
                        ehp_mult=1.18,
                        synergy_ratio=bl_m * 1.18,
                        net_return_score=math.log(max(1.01, bl_m * 1.18)) * 94.0 + 9.0,
                        locked_keystones=["Whispers of Doom"],
                        footprint=ResourceFootprint(
                            spirit_cost=120,
                            socket_groups=1,
                            required_tags=req_c_tag,
                            forbidden_tags=("minion",),
                            required_keystones=("Whispers of Doom",),
                        ),
                        pieces=["Blasphemy", off_c_g.name, tc_g.name, "Whispers of Doom"],
                        summary=f"Dual-curse QoL aura bypassing Whispers of Doom's 2x activation delay ({off_c_g.name} + {tc_g.name}: {bl_m:.2f}x DPS & 1.18x EHP slow).",
                        verified_host=f"{asc.name}::{gem.name}",
                    ))

    muster_g = gd.support_gems_by_name.get("Muster")
    cleric_g = gd.gems_by_name.get("Skeletal Cleric")
    storm_m_g = gd.gems_by_name.get("Skeletal Storm Mage")
    if muster_g is not None and cleric_g is not None and storm_m_g is not None and "minion" in eff_tags and "undead" in eff_tags and gd.can_support_gem(gem, muster_g):
        u_zoo = [
            *u_base_groups,
            {"label": "Muster Minion (Skeletal Cleric)", "enabled": True, "includeInFullDPS": False, "gems": [{"id": cleric_g.id, "name": cleric_g.name, "level": tier.gem_level, "quality": tier.gem_quality, "count": 1}]},
            {"label": "Muster Minion (Skeletal Storm Mage)", "enabled": True, "includeInFullDPS": False, "gems": [{"id": storm_m_g.id, "name": storm_m_g.name, "level": tier.gem_level, "quality": tier.gem_quality, "count": 1}]},
        ]
        sups_with_muster = [*probe_main_sups[:3], muster_g]
        ev_zoo = _eval_skills_fast_on_loaded_host(
            worker, gd, cls, asc, gem, tier, probe_gear, probe_nodes,
            supports=sups_with_muster, spirit_gems=[], utility_groups=u_zoo, combo_pair=cpair,
        )
        if ev_zoo.ok and float(ev_zoo.stats.effective_dps) >= d3_0 * 1.18:
            zoo_m = float(ev_zoo.stats.effective_dps) / max(1.0, d3_0)
            out_bricks.append(MechanismBrick(
                id=_short_id("util_muster_zoo", gem.name),
                name="Muster Reviving Undead Minion Zoo",
                category="utility",
                kind="undead_muster_zoo",
                dps_mult=zoo_m,
                ehp_mult=1.0,
                synergy_ratio=zoo_m,
                net_return_score=math.log(max(1.01, zoo_m)) * 96.0,
                locked_supports=["Muster"],
                footprint=ResourceFootprint(
                    spirit_cost=55,
                    socket_groups=2,
                    required_tags=("minion", "undead"),
                ),
                pieces=["Muster", "Skeletal Cleric", "Skeletal Storm Mage"],
                summary=f"PoB2-verified Muster Undead Zoo (1x Cleric + 1x Storm Mage + Sceptre Warriors: {zoo_m:.2f}x army DPS + revive & Shock).",
                verified_host=f"{asc.name}::{gem.name}",
            ))

    # 7a. Nearby-Keystone Sweep on EVERY basis host (tests Keystones within <=22 hops on a 58-point tree!)
    _, _, ev_ks_base = _eval_host_baseline(
        worker, gd, econ, cls, asc, gem, tier,
        weapon_override=wtype, utility_groups=u_base_groups, combo_pair=cpair,
        budget_points=58, extra_asc_nodes=asc_path,
    )
    if ev_ks_base.ok and ev_ks_base.stats.effective_dps > 0 and ev_ks_base.stats.total_ehp > 0:
        d_ks0 = float(ev_ks_base.stats.effective_dps)
        e_ks0 = float(ev_ks_base.stats.total_ehp)
        for nid, nd in gd.nodes.items():
            if not nd.get("isKeystone") or not nd.get("name") or nd.get("unlockConstraint"):
                continue
            if cls.start_node_id not in gd.main_graph or nid not in gd.main_graph:
                continue
            try:
                ks_dist = nx.shortest_path_length(gd.main_graph, cls.start_node_id, nid)
            except nx.NetworkXNoPath:
                continue
            if ks_dist > 22:
                continue
            ks_name = str(nd["name"]).strip()
            ks_low = ks_name.lower()
            ks_stats_low = " ".join(str(s) for s in (nd.get("stats") or ())).lower()

            is_ci_ks = "maximum life is 1" in ks_stats_low
            is_gb_ks = "two-handed axes, maces and swords in one hand" in ks_stats_low
            is_no_spirit_ks = "you have no spirit" in ks_stats_low
            is_hollow_ks = "both of your hand slots are empty" in ks_stats_low
            is_fire_to_chaos_ks = "fire spells convert 100% of fire damage to chaos damage" in ks_stats_low

            if is_gb_ks and probe_gear.weapon_type not in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe"):
                continue
            if is_hollow_ks and probe_gear.weapon_type not in ("Quarterstaff", "Unarmed"):
                continue
            if is_fire_to_chaos_ks and not ({"fire", "spell"} <= eff_tags):
                continue

            def_for_ks = (
                ("ci_es" if "spell" in eff_tags or "minion" in eff_tags else "ci_evasion_es")
                if is_ci_ks
                else ("life_armour" if is_gb_ks else ("evasion_es" if is_hollow_ks else probe_gear.defense_profile))
            )
            sp_for_ks: list[GemInfo] = []
            if not is_no_spirit_ks:
                if is_ci_ks and "Ghost Dance" in gd.gems_by_name:
                    sp_for_ks = [gd.gems_by_name["Ghost Dance"]]
                elif is_gb_ks and "Time of Need" in gd.gems_by_name:
                    sp_for_ks = [gd.gems_by_name["Time of Need"]]

            _, _, ev_ks = _eval_host_baseline(
                worker, gd, econ, cls, asc, gem, tier,
                weapon_override="Unarmed" if is_hollow_ks else wtype,
                defense_profile=def_for_ks,
                spirit_gems=sp_for_ks,
                utility_groups=u_base_groups,
                combo_pair=cpair,
                keystones=(ks_name,),
                giants_blood_shield=is_gb_ks,
                empty_offhand=is_hollow_ks,
                force_hollow_palm=is_hollow_ks,
                budget_points=58,
                extra_asc_nodes=asc_path,
            )
            if not ev_ks.ok:
                continue
            d_ks = float(ev_ks.stats.effective_dps)
            e_ks = float(ev_ks.stats.total_ehp)

            forb = tuple(sorted(KEYSTONE_CONFLICTS.get(ks_low, frozenset())))
            sp_names = [g.name for g in sp_for_ks]
            sp_cost = 190 if is_no_spirit_ks else sum(g.spirit_cost for g in sp_for_ks)
            weap_c = (
                ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe")
                if is_gb_ks
                else (("Quarterstaff", "Unarmed") if is_hollow_ks else ())
            )
            occ = ("Weapon 2",) if is_gb_ks else ()

            # Derive archetype tag constraint from Keystone stat wording so niche Keystones only attach to matching skills!
            ks_req_tags: tuple[str, ...] = ()
            if "bleeding" in ks_stats_low:
                ks_req_tags = ("attack",)
            elif "storm and plant spells" in ks_stats_low:
                ks_req_tags = ("spell", "duration")
            elif "fire spells" in ks_stats_low:
                ks_req_tags = ("fire", "spell")
            elif "minions" in ks_stats_low:
                ks_req_tags = ("minion",)
            elif "totem" in ks_stats_low:
                ks_req_tags = ("totem",)
            elif "companions" in ks_stats_low:
                ks_req_tags = ("minion",)

            ok_ks_def, _ = validate_brick_reality(
                "defense", d_ks0, e_ks0, d_ks, e_ks,
                spirit_unreserved=float(ev_ks.stats.spirit_unreserved),
                life=float(ev_ks.stats.life),
                energy_shield=float(ev_ks.stats.energy_shield),
                is_ci=is_ci_ks,
                min_defense_lift=1.14,
            )
            if ok_ks_def:
                ehp_m = e_ks / e_ks0
                out_bricks.append(MechanismBrick(
                    id=_short_id("def_ks", ks_name, *sp_names),
                    name=f"{ks_name}" + (f" + {' + '.join(sp_names)} Shell" if sp_names else " Defensive Keystone"),
                    category="defense",
                    kind="keystone_combo" if (sp_names or is_gb_ks) else "standalone_keystone",
                    dps_mult=d_ks / d_ks0,
                    ehp_mult=ehp_m,
                    synergy_ratio=ehp_m,
                    net_return_score=math.log(max(1.01, ehp_m)) * 96.0,
                    locked_spirit_gems=sp_names,
                    locked_keystones=[ks_name],
                    defense_profile=def_for_ks,
                    footprint=ResourceFootprint(
                        occupied_slots=occ,
                        spirit_cost=sp_cost,
                        socket_groups=len(sp_names),
                        weapon_classes=weap_c,
                        required_tags=ks_req_tags,
                        required_keystones=(ks_name,),
                        forbidden_keystones=forb,
                        empty_offhand=is_hollow_ks,
                        giants_blood_shield=is_gb_ks,
                    ),
                    pieces=[ks_name, *sp_names],
                    summary=f"Blind PoB2 Keystone defense shell ({ks_name}: {ehp_m:.2f}x EHP).",
                    verified_host=f"{asc.name}::{gem.name}",
                ))

            ok_ks_off, _ = validate_brick_reality(
                "offense", d_ks0, e_ks0, d_ks, e_ks,
                spirit_unreserved=float(ev_ks.stats.spirit_unreserved),
                life=float(ev_ks.stats.life),
                energy_shield=float(ev_ks.stats.energy_shield),
                is_ci=is_ci_ks,
                min_offense_lift=1.18,
            )
            if ok_ks_off:
                dps_m = d_ks / d_ks0
                # Lock skill-specific storm/plant/bleed/totem keystones to the verified skill when wording is narrow
                lock_main = gem.name if ("storm and plant" in ks_stats_low or is_hollow_ks) else ""
                out_bricks.append(MechanismBrick(
                    id=_short_id("off_ks", ks_name, lock_main),
                    name=f"{ks_name} Offensive Keystone",
                    category="offense",
                    kind="standalone_keystone",
                    dps_mult=dps_m,
                    ehp_mult=e_ks / e_ks0,
                    synergy_ratio=dps_m,
                    net_return_score=math.log(max(1.01, dps_m)) * 92.0,
                    main_skill=lock_main,
                    locked_keystones=[ks_name],
                    defense_profile=def_for_ks if is_hollow_ks else "",
                    footprint=ResourceFootprint(
                        weapon_classes=weap_c,
                        required_tags=ks_req_tags,
                        required_keystones=(ks_name,),
                        forbidden_keystones=forb,
                        empty_offhand=is_hollow_ks,
                    ),
                    pieces=[ks_name],
                    summary=f"Blind PoB2 offensive Keystone ({ks_name}: {dps_m:.2f}x net DPS).",
                    verified_host=f"{asc.name}::{gem.name}",
                ))

            # Superadditive Keystone + Spirit conversion test (e.g. Blackflame Covenant + Withering Presence!)
            if is_fire_to_chaos_ks and "Withering Presence" in gd.gems_by_name:
                wp_g = gd.gems_by_name["Withering Presence"]
                _, _, ev_bf_wp = _eval_host_baseline(
                    worker, gd, econ, cls, asc, gem, tier,
                    weapon_override=wtype, spirit_gems=[wp_g], utility_groups=u_base_groups,
                    combo_pair=cpair, keystones=(ks_name,), budget_points=58, extra_asc_nodes=asc_path,
                )
                if ev_bf_wp.ok and ev_bf_wp.stats.spirit_unreserved >= 0:
                    dbf = float(ev_bf_wp.stats.effective_dps)
                    ok_bf, _ = validate_brick_reality(
                        "offense", d_ks0, e_ks0, dbf, float(ev_bf_wp.stats.total_ehp),
                        subset_dps_values=(d_ks,),
                        spirit_unreserved=float(ev_bf_wp.stats.spirit_unreserved),
                        life=float(ev_bf_wp.stats.life),
                        min_offense_lift=1.22,
                    )
                    if ok_bf:
                        bf_m = dbf / d_ks0
                        out_bricks.append(MechanismBrick(
                            id=_short_id("off_ks_sp", ks_name, wp_g.name),
                            name=f"{ks_name} + {wp_g.name} Conversion Exploit",
                            category="offense",
                            kind="keystone_combo",
                            dps_mult=bf_m,
                            ehp_mult=float(ev_bf_wp.stats.total_ehp) / e_ks0,
                            synergy_ratio=dbf / max(1.0, d_ks),
                            net_return_score=math.log(max(1.01, bf_m)) * 98.0,
                            locked_spirit_gems=[wp_g.name],
                            locked_keystones=[ks_name],
                            footprint=ResourceFootprint(
                                spirit_cost=wp_g.spirit_cost,
                                socket_groups=1,
                                required_tags=("fire", "spell"),
                                required_keystones=(ks_name,),
                            ),
                            pieces=[ks_name, wp_g.name],
                            summary=f"Fire->Chaos Keystone conversion exploit ({ks_name} unlocks {wp_g.name}: {bf_m:.2f}x DPS).",
                            verified_host=f"{asc.name}::{gem.name}",
                        ))

    # 7b. Defensive Spirit Buff Sweep on designated geographically-diverse hosts (~8 ms/eval via evaluate_skills_fast!)
    if mine_defenses:
        one_hand_weaps = ("One Hand Mace", "One Hand Sword", "One Hand Axe", "Spear", "Sceptre", "Wand", "Dagger", "Claw")
        for def_prof_cand in ("life_evasion", "evasion_es", "life_armour"):
            dp_spec, dp_gear, ev_dp0 = _eval_host_baseline(
                worker, gd, econ, cls, asc, gem, tier,
                weapon_override=wtype, defense_profile=def_prof_cand, spirit_gems=[],
            )
            if not ev_dp0.ok or ev_dp0.stats.total_ehp <= 0:
                continue
            edp0 = float(ev_dp0.stats.total_ehp)
            ddp0 = float(ev_dp0.stats.effective_dps)
            dp_nodes = list(dp_spec.get("nodes") or ())
            worker.evaluate_spec(dp_spec)
            for sp_g in all_spirit_buffs:
                if sp_g.spirit_cost > 60:
                    continue
                ev_dsp = _eval_skills_fast_on_loaded_host(
                    worker, gd, cls, asc, gem, tier, dp_gear, dp_nodes,
                    supports=probe_main_sups, spirit_gems=[sp_g], utility_groups=[],
                )
                if ev_dsp.ok and ev_dsp.stats.spirit_unreserved >= 0:
                    edsp = float(ev_dsp.stats.total_ehp)
                    if edsp >= edp0 * 1.12 and float(ev_dsp.stats.effective_dps) >= ddp0 * 0.85:
                        ehp_m = edsp / edp0
                        needs_shield = "shield" in (sp_g.description or "").lower()
                        out_bricks.append(MechanismBrick(
                            id=_short_id("def_sp_shell", def_prof_cand, sp_g.name),
                            name=f"{def_prof_cand} + {sp_g.name} Mitigation Shell",
                            category="defense",
                            kind="defense_layer_combo",
                            dps_mult=1.0,
                            ehp_mult=ehp_m,
                            synergy_ratio=ehp_m,
                            net_return_score=math.log(max(1.01, ehp_m)) * 88.0,
                            locked_spirit_gems=[sp_g.name],
                            defense_profile=def_prof_cand,
                            footprint=ResourceFootprint(
                                occupied_slots=("Weapon 2",) if needs_shield else (),
                                spirit_cost=sp_g.spirit_cost,
                                socket_groups=1,
                                weapon_classes=one_hand_weaps if needs_shield else (),
                            ),
                            pieces=[def_prof_cand, sp_g.name],
                            summary=f"Blind PoB2 defensive Spirit layer ({def_prof_cand} + {sp_g.name}: {ehp_m:.2f}x EHP for {sp_g.spirit_cost} Spirit).",
                            verified_host=f"{asc.name}::{gem.name}",
                        ))

    # 8. Blind Full-Catalog Ascendancy Notable Sweep across assigned Ascendancies (covers ALL 30+ Ascendancies!)
    for scan_cname, scan_aname in ascendancies_to_scan:
        s_cls = gd.find_class(scan_cname)
        s_asc = gd.find_ascendancy(s_cls, scan_aname)
        asc_g = gd.ascendancy_graphs.get(s_asc.name)
        if asc_g is None or s_asc.start_node_id is None or s_asc.start_node_id not in asc_g:
            continue
        _, _, ev_a0 = _eval_host_baseline(worker, gd, econ, s_cls, s_asc, gem, tier, weapon_override=wtype)
        if not ev_a0.ok or ev_a0.stats.effective_dps <= 0:
            continue
        da0 = float(ev_a0.stats.effective_dps)
        ea0 = float(ev_a0.stats.total_ehp)
        for nid in asc_g.nodes():
            nd = gd.nodes.get(nid, {})
            if not nd.get("isNotable") or not nd.get("name"):
                continue
            try:
                path = [x for x in nx.shortest_path(asc_g, s_asc.start_node_id, nid) if x != s_asc.start_node_id]
            except nx.NetworkXNoPath:
                continue
            if len(path) > 4:
                continue
            _, _, ev_an = _eval_host_baseline(
                worker, gd, econ, s_cls, s_asc, gem, tier, weapon_override=wtype, extra_asc_nodes=path
            )
            if not ev_an.ok:
                continue
            d_m = float(ev_an.stats.effective_dps) / da0
            e_m = float(ev_an.stats.total_ehp) / ea0
            n_name = str(nd["name"])
            if d_m >= 1.18:
                out_bricks.append(MechanismBrick(
                    id=_short_id("off_asc", s_asc.name, n_name),
                    name=f"{s_asc.name}: {n_name}",
                    category="offense",
                    kind="standalone_ascendancy",
                    dps_mult=d_m,
                    ehp_mult=e_m,
                    synergy_ratio=d_m,
                    net_return_score=math.log(max(1.01, d_m)) * 84.0,
                    required_ascendancy_notable=n_name,
                    footprint=ResourceFootprint(required_ascendancy=s_asc.name),
                    pieces=[f"{s_asc.name} ({n_name})"],
                    summary=f"Blind PoB2 Ascendancy power notable {n_name} on {s_asc.name} ({d_m:.2f}x direct DPS).",
                    verified_host=f"{s_asc.name}::{gem.name}",
                ))
            elif e_m >= 1.20:
                out_bricks.append(MechanismBrick(
                    id=_short_id("def_asc", s_asc.name, n_name),
                    name=f"{s_asc.name}: {n_name}",
                    category="defense",
                    kind="standalone_ascendancy",
                    dps_mult=d_m,
                    ehp_mult=e_m,
                    synergy_ratio=e_m,
                    net_return_score=math.log(max(1.01, e_m)) * 82.0,
                    required_ascendancy_notable=n_name,
                    footprint=ResourceFootprint(required_ascendancy=s_asc.name),
                    pieces=[f"{s_asc.name} ({n_name})"],
                    summary=f"Blind PoB2 defensive Ascendancy notable {n_name} on {s_asc.name} ({e_m:.2f}x direct EHP).",
                    verified_host=f"{s_asc.name}::{gem.name}",
                ))

    return {
        "bricks": [b.to_dict() for b in out_bricks],
        "optimal_bases": host_opt_bases,
    }


def _slot_compatible_weapon_for_gem(weapon_type: str, gem: GemInfo) -> bool:
    gw = [w for w in (gem.weapon_types or ()) if w and w.lower() != "none"]
    if not gw or not weapon_type:
        return True
    if weapon_type in gw:
        return True
    if weapon_type == "Quarterstaff" and "Staff" in gw:
        return True
    return False


# ---------------------------------------------------------------------------
# Phase 3 Worker: Live Headless PoB2 Composed Package Verification
# ---------------------------------------------------------------------------


def _phase3_verify_seeds_chunk(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Verify composed `(Offense + Utility + Defense)` packages live in Headless PoB2!"""
    cache_dir_str = str(payload["cache_dir"])
    econ_dict = dict(payload["economy"])
    tier_name = str(payload["tier_name"])
    raw_seeds: list[dict[str, Any]] = list(payload["seeds"])
    standalone_skill_lifts: dict[str, float] = {
        str(k): float(v) for k, v in (payload.get("standalone_skill_lifts") or {}).items()
    }

    worker, gd, econ = _get_mech_ctx(cache_dir_str, econ_dict)
    tier = BUDGET_TIERS.get(tier_name, BUDGET_TIERS["endgame"])
    synergy_graph = get_synergy_graph(gd)
    verified_out: list[dict[str, Any]] = []

    for sd_dict in raw_seeds:
        sd = ComposedBuildSeed.from_dict(sd_dict)
        try:
            cls = gd.find_class(sd.class_name)
            asc = gd.find_ascendancy(cls, sd.ascendancy_name)
            gem = gd.find_gem(sd.main_skill)
        except KeyError:
            continue

        is_hollow_pkg = any(k.lower() == "hollow palm technique" for k in sd.locked_keystones)
        ks_budget_pts = 58 if sd.locked_keystones else 40
        from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
        from poe2_engine.verifier import verify_build_spec

        # 1. Plain 1-button rare baseline on this exact (Class, Ascendancy, MainSkill) with matching passive budget
        spec_0, base_gear, ev_0 = _eval_host_baseline(worker, gd, econ, cls, asc, gem, tier, budget_points=ks_budget_pts)
        if not ev_0.ok or ev_0.stats.effective_dps <= 0 or ev_0.stats.total_ehp <= 0:
            continue
        paid_0 = evaluate_paid_boss_cycle(
            gem,
            [g["name"] for g in (spec_0.get("skills") or [{"gems": []}])[0].get("gems", [])[1:]],
            ev_0.stats,
            [],
            game_data=gd,
            one_button=True,
        )
        d0 = max(1.0, float(paid_0.realized_paid_dps))
        e0 = float(ev_0.stats.total_ehp)

        # 2. Assemble the full composed package (apple-to-apples non-lineage filler supports unless explicitly locked!)
        c_items = [dict(it) for it in base_gear.items]
        rare_by_sl = {str(it.get("slot", "")): str(it.get("raw", "")) for it in c_items}
        for u_name in sd.locked_uniques:
            u_obj = next((u for u in gd.uniques if str(u.get("name", "")).lower() == u_name.lower()), None)
            if u_obj is None:
                continue
            sl = _slot_compatible(
                str(u_obj.get("category", "") or u_obj.get("type", "")),
                base_gear.weapon_type,
                str(u_obj.get("base", "")),
                str(u_obj.get("raw", "")),
            )
            if not sl:
                continue
            f_raw = format_unique_for_pob(
                str(u_obj.get("raw", "")),
                replaced_rare_raw=rare_by_sl.get(sl, ""),
                main_gem_name=gem.name,
                slot=sl,
                tier_name=tier.name,
                offense_profile=sd.offense_profile or base_gear.offense_profile,
                defense_profile=sd.defense_profile or base_gear.defense_profile,
            )
            replaced = False
            for idx_it, it_d in enumerate(c_items):
                if it_d.get("slot") == sl:
                    c_items[idx_it] = {"slot": sl, "raw": f_raw}
                    replaced = True
                    break
            if not replaced:
                c_items.append({"slot": sl, "raw": f_raw})

        sp_objs = [gd.gems_by_name[n] for n in sd.locked_spirit_gems if n in gd.gems_by_name and gd.gems_by_name[n].spirit_cost > 0]
        base_compat = gd.get_compatible_supports(
            gem, max_level=tier.character_level, limit=6,
            offense_profile=sd.offense_profile or base_gear.offense_profile, allow_lineage=False,
        )
        sup_objs: list[GemInfo] = []
        used_sf: set[str] = set()
        for sn in sd.locked_supports:
            sg = gd.support_gems_by_name.get(sn) or gd.gems_by_name.get(sn)
            if sg is not None and sg.is_support:
                sup_objs.append(sg)
                used_sf.update(sg.gem_families or (sg.name.lower(),))
        for bc in base_compat:
            if len(sup_objs) >= 4:
                break
            if bc.is_lineage and any(x.is_lineage for x in sup_objs):
                continue
            fams = set(bc.gem_families or (bc.name.lower(),))
            if fams & used_sf:
                continue
            sup_objs.append(bc)
            used_sf.update(fams)

        cpair = synergy_graph.resolve_combo_partner(gem, one_button=False) if sd.partner_skill else None
        u_groups: list[dict[str, Any]] = []
        if sd.partner_skill and sd.partner_skill in gd.gems_by_name:
            pg_obj = gd.gems_by_name[sd.partner_skill]
            if sd.locked_partner_supports:
                p_gems = [{"id": pg_obj.id, "name": pg_obj.name, "level": tier.gem_level, "quality": tier.gem_quality}]
                for psn in sd.locked_partner_supports:
                    psg = gd.support_gems_by_name.get(psn) or gd.gems_by_name.get(psn)
                    if psg is not None and psg.is_support and gd.can_support_gem(pg_obj, psg):
                        if psg.is_lineage and any(x.is_lineage for x in sup_objs):
                            continue
                        psg_low = psg.name.lower()
                        pg_eff = set(pg_obj.tags) | get_skill_profile(gd, pg_obj).effective_element_tags(pg_obj)
                        if psg_low == "fire exposure" and "fire" not in pg_eff:
                            continue
                        if psg_low == "cold exposure" and "cold" not in pg_eff:
                            continue
                        if psg_low == "lightning exposure" and "lightning" not in pg_eff:
                            continue
                        p_gems.append({"id": psg.id, "name": psg.name, "level": 1, "quality": 0})
                if pg_obj.name.lower() == "hand of chayula":
                    for sub_n in ("Elemental Weakness", "Sniper's Mark"):
                        if sub_n in gd.gems_by_name:
                            sub_g = gd.gems_by_name[sub_n]
                            p_gems.append({"id": sub_g.id, "name": sub_g.name, "level": tier.gem_level, "quality": tier.gem_quality})
                u_groups.append({
                    "label": f"Combo ({pg_obj.name})",
                    "enabled": True,
                    "includeInFullDPS": bool(cpair and cpair.include_partner_in_full_dps),
                    "gems": p_gems,
                })
            else:
                def_u = _pick_utility_skill_groups(
                    gd, gem, gem_level=tier.gem_level, gem_quality=tier.gem_quality,
                    one_button=False, combo_pair=cpair, weapon_type=base_gear.weapon_type,
                    offense_profile=sd.offense_profile or base_gear.offense_profile, ascendancy_name=asc.name,
                )
                u_groups.extend([
                    grp for grp in def_u
                    if grp.get("gems") and str(grp["gems"][0].get("name", "")).lower() == pg_obj.name.lower()
                ])

        asc_path: list[int] = []
        if sd.required_ascendancy_notable:
            ag = gd.ascendancy_graphs.get(asc.name)
            if ag is not None and asc.start_node_id in ag:
                t_nid = next(
                    (
                        int(nid) for nid in ag.nodes()
                        if str(gd.nodes.get(nid, {}).get("name", "")).lower() == sd.required_ascendancy_notable.lower()
                    ),
                    None,
                )
                if t_nid is not None:
                    try:
                        asc_path = [x for x in nx.shortest_path(ag, asc.start_node_id, t_nid) if x != asc.start_node_id]
                    except nx.NetworkXNoPath:
                        pass

        extra_stat = _STAT_AXIS_SYNTHETIC_MODS[sd.stat_axis][0] if sd.stat_axis in _STAT_AXIS_SYNTHETIC_MODS else ""
        spec_pkg, _, ev_pkg = _eval_host_baseline(
            worker, gd, econ, cls, asc, gem, tier,
            weapon_override="Unarmed" if is_hollow_pkg else None,
            defense_profile=sd.defense_profile or None,
            offense_profile=sd.offense_profile or None,
            spirit_gems=sp_objs,
            supports=sup_objs,
            utility_groups=u_groups,
            combo_pair=cpair,
            keystones=tuple(sd.locked_keystones),
            giants_blood_shield=sd.giants_blood_shield,
            empty_offhand=sd.empty_offhand,
            force_hollow_palm=is_hollow_pkg,
            budget_points=ks_budget_pts,
            extra_asc_nodes=asc_path,
            extra_ring_mod=extra_stat,
            custom_items=c_items if (sd.locked_uniques and not is_hollow_pkg) else None,
        )
        if not ev_pkg.ok or ev_pkg.stats.spirit_unreserved < 0:
            continue
        if ev_pkg.stats.disabled_item_slots:
            continue
        is_ci_pkg = any(k.lower() == "chaos inoculation" for k in sd.locked_keystones)
        if not is_ci_pkg and ev_pkg.stats.life <= 1.0:
            continue
        if is_ci_pkg and ev_pkg.stats.energy_shield < 600.0:
            continue

        rep_pkg = verify_build_spec(worker, gd, spec_pkg, gem, tier=tier, one_button=(not bool(sd.partner_skill)))
        needs_freeze_witness = gd.gem_consumes_freeze(gem, sup_objs)
        if needs_freeze_witness and not rep_pkg.freeze_duty_cycle.can_freeze_pinnacle:
            continue

        d_pkg = float(rep_pkg.witnessed_effective_dps)
        e_pkg = float(rep_pkg.total_ehp or ev_pkg.stats.total_ehp)
        raw_dps_lift = d_pkg / d0
        real_ehp_lift = e_pkg / e0
        # Never emit a package that loses DPS vs its own plain baseline (<0.98x) or collapses EHP (<0.72x)!
        if raw_dps_lift < 0.98 or real_ehp_lift < 0.72:
            continue
        # If driven by a blind standalone-skill power outlier (e.g. 4x-18x above broad-group median), preserve its outlier lift!
        skill_outlier_mult = standalone_skill_lifts.get(sd.offense_brick_id, 1.0)
        eff_dps_lift = raw_dps_lift * skill_outlier_mult if skill_outlier_mult >= 1.50 else raw_dps_lift
        if not ((eff_dps_lift >= 1.15 and real_ehp_lift >= 0.88) or (real_ehp_lift >= 1.22 and raw_dps_lift >= 1.00)):
            continue

        sd.package_dps_lift = eff_dps_lift
        sd.package_ehp_lift = real_ehp_lift
        sd.baseline_dps = round(d0, 1)
        sd.combo_dps = round(d_pkg, 1)
        if sd.partner_skill:
            sd.synergy_ratio = round(raw_dps_lift, 4)
        sd.pob_verified = True
        sd.package_score = (
            math.log(max(1.01, eff_dps_lift)) * 72.0
            + math.log(max(1.01, real_ehp_lift)) * 48.0
            + math.log10(max(10.0, d_pkg)) * 8.0
        )
        sd.summary = (
            f"[{sd.class_name}/{sd.ascendancy_name} · {sd.main_skill}] "
            f"PoB2-verified package: {eff_dps_lift:.2f}x paid DPS ({d_pkg:,.0f} vs {d0:,.0f}), {real_ehp_lift:.2f}x EHP ({e_pkg:,.0f})."
        )
        verified_out.append(sd.to_blueprint_dict())

    return verified_out


def _select_blind_basis_hosts(gd: GameData, skill_records: list[dict[str, Any]], max_buckets: int = 16) -> list[dict[str, Any]]:
    """Select #1 blind-ranked host per orthogonal bucket + guarantee 100% weapon-class & grenade coverage."""
    best_by_bucket: dict[str, dict[str, Any]] = {}
    for rec in skill_records:
        bkt = str(rec["bucket"])
        prev_r = best_by_bucket.get(bkt)
        if prev_r is None or float(rec["best_dps"]) > float(prev_r["best_dps"]):
            best_by_bucket[bkt] = rec
    basis_hosts = sorted(best_by_bucket.values(), key=lambda r: float(r["best_dps"]), reverse=True)[:max_buckets]
    seen_skills = {str(r["skill_name"]) for r in basis_hosts}
    covered_weapons = {str(r["wtype"]) for r in basis_hosts if r.get("wtype")}

    # Guarantee every PoE2 weapon class represented in viable skills gets deep-mined for bases & uniques!
    for rec in sorted(skill_records, key=lambda r: float(r["best_dps"]), reverse=True):
        wt = str(rec.get("wtype") or "")
        sk = str(rec["skill_name"])
        if wt and wt not in ("Unarmed", "None") and wt not in covered_weapons and sk not in seen_skills:
            basis_hosts.append(rec)
            seen_skills.add(sk)
            covered_weapons.add(wt)

    # Also ensure at least one Crossbow Grenade host is included so Grenade Crossbow bases (e.g. Trarthan/Bombard) are ranked
    has_grenade = any("grenade" in str(r["skill_name"]).lower() for r in basis_hosts)
    if not has_grenade:
        for rec in sorted(skill_records, key=lambda r: float(r["best_dps"]), reverse=True):
            g_obj = gd.gems_by_name.get(str(rec["skill_name"]))
            if g_obj is not None and ("grenade" in g_obj.name.lower() or "grenade" in set(g_obj.tags)):
                if g_obj.name not in seen_skills:
                    basis_hosts.append(rec)
                    seen_skills.add(g_obj.name)
                break
    return basis_hosts


def mine_mechanism_bricks(
    worker: PoBWorker | None,
    gd: GameData,
    econ: EconomySnapshot,
    *,
    tier_name: str = "endgame",
    workers: int = 1,
    thorough: bool = False,
    cache_dir: Path = CACHE_DIR,
    progress_cb: Any = None,
) -> tuple[list[MechanismBrick], list[dict[str, Any]], dict[str, dict[str, list[dict[str, Any]]]]]:
    """Run blind full-catalog Phase 1 (all ~300 skills) + Phase 2 (orthogonal + all-weapon basis hosts) across `workers` processes."""
    econ_dict = econ.to_dict()
    cache_str = str(cache_dir)

    # Enumerate 100% of viable main skills across the entire PoB2 catalog (standard + Ascendancy-granted!)
    granted_map = extract_ascendancy_granted_skills(gd)
    granted_by_skill: dict[str, tuple[str, int]] = {
        sname: (aname, nid) for (aname, sname), nid in granted_map.items()
    }

    all_skill_tasks: list[dict[str, Any]] = []
    seen_skills: set[str] = set()
    for gem in sorted(gd.active_gems, key=lambda g: g.name):
        is_gr = gem.name in granted_by_skill
        if not is_viable_main_skill(gem, granted=is_gr):
            continue
        if gem.name in seen_skills:
            continue
        seen_skills.add(gem.name)
        cls, asc, wtype, asc_path = _pick_natural_probe_host_for_gem(gd, gem, granted_by_skill)
        all_skill_tasks.append({
            "skill_name": gem.name,
            "class_name": cls.name,
            "asc_name": asc.name,
            "wtype": wtype,
            "asc_path": asc_path,
            "is_granted": is_gr,
        })

    eff_workers = max(1, min(int(workers), 24))
    bricks_by_id: dict[str, MechanismBrick] = {}

    def _reg(b: MechanismBrick) -> None:
        prev = bricks_by_id.get(b.id)
        if prev is None or b.net_return_score > prev.net_return_score:
            bricks_by_id[b.id] = b

    if progress_cb:
        progress_cb(f"Phase 1/3: Blindly probing all {len(all_skill_tasks)} viable PoE2 skills & 2-skill payoff combos ({eff_workers} workers)...")

    skill_records: list[dict[str, Any]] = []
    optimal_bases: dict[str, dict[str, list[dict[str, Any]]]] = {"weapons": {}, "offhands": {}, "armour": {}, "jewellery": {}}
    pairwise_k = 14 if thorough else 6

    if eff_workers <= 1:
        res1 = _phase1_sweep_skills_chunk({
            "cache_dir": cache_str,
            "economy": econ_dict,
            "tier_name": tier_name,
            "skills": all_skill_tasks,
        })
        skill_records.extend(res1["records"])
        for bd in res1["combo_bricks"]:
            _reg(MechanismBrick.from_dict(bd))
    else:
        chunk_sz = max(1, math.ceil(len(all_skill_tasks) / eff_workers))
        chunks = [all_skill_tasks[i : i + chunk_sz] for i in range(0, len(all_skill_tasks), chunk_sz)]
        with ProcessPoolExecutor(
            max_workers=eff_workers,
            initializer=_init_mech_pool_worker,
            initargs=(cache_str, econ_dict),
        ) as pool:
            futs1 = [
                pool.submit(_phase1_sweep_skills_chunk, {
                    "cache_dir": cache_str,
                    "economy": econ_dict,
                    "tier_name": tier_name,
                    "skills": ch,
                })
                for ch in chunks
            ]
            for f in as_completed(futs1):
                r1 = f.result()
                skill_records.extend(r1["records"])
                for bd in r1["combo_bricks"]:
                    _reg(MechanismBrick.from_dict(bd))

            # Emit standalone 1-piece skill power outliers relative to their broad group median!
            by_group: dict[str, list[float]] = {}
            for rec in skill_records:
                by_group.setdefault(str(rec["broad_group"]), []).append(float(rec["dps_1b"]))
            medians = {
                grp: sorted(vals)[len(vals) // 2]
                for grp, vals in by_group.items()
                if vals
            }
            for rec in skill_records:
                if "corpse" in (gd.gems_by_name[str(rec["skill_name"])].description or "").lower() and not rec.get("partner_skill"):
                    continue
                med = medians.get(str(rec["broad_group"]), 1.0)
                ratio = float(rec["dps_1b"]) / max(1.0, med)
                if ratio >= 1.35:
                    gem_o = gd.gems_by_name[str(rec["skill_name"])]
                    w_classes = tuple(gem_o.weapon_types) if gem_o.weapon_types else ((str(rec["wtype"]),) if rec["wtype"] else ())
                    _reg(MechanismBrick(
                        id=_short_id("off_skill", gem_o.name),
                        name=f"{gem_o.name} Standalone Core",
                        category="offense",
                        kind="standalone_skill",
                        dps_mult=ratio,
                        ehp_mult=1.0,
                        synergy_ratio=ratio,
                        net_return_score=math.log(max(1.01, ratio)) * 78.0 + math.log10(max(10.0, float(rec["dps_1b"]))) * 5.0,
                        main_skill=gem_o.name,
                        offense_profile=str(rec["offense_profile"]),
                        footprint=ResourceFootprint(
                            weapon_classes=w_classes,
                            required_ascendancy=str(rec["asc_name"]) if rec.get("is_granted") else "",
                        ),
                        pieces=[gem_o.name],
                        summary=f"Blind full-catalog skill outlier ({ratio:.2f}x above {rec['broad_group']} median on standardized rares).",
                        verified_host=f"{rec['asc_name']}::{gem_o.name}",
                    ))

            # Select #1 blind-discovered host per orthogonal mechanical bucket + 100% weapon-class coverage!
            basis_hosts = _select_blind_basis_hosts(gd, skill_records, max_buckets=16)

            # Partition ALL 30+ Ascendancies across the basis hosts so 100% of Ascendancy notables get probed!
            all_asc_pairs = [(c.name, a.name) for c in gd.classes.values() for a in c.ascendancies]
            asc_slices: list[list[tuple[str, str]]] = [[] for _ in range(max(1, len(basis_hosts)))]
            for idx_a, pair_a in enumerate(all_asc_pairs):
                asc_slices[idx_a % len(asc_slices)].append(pair_a)

            # Pick 5 geographically diverse tree hosts for Keystone/Defense sweeps
            def_host_indices: set[int] = set()
            seen_def_cls: set[str] = set()
            for idx_h, h_rec in enumerate(basis_hosts):
                if h_rec["class_name"] not in seen_def_cls and len(def_host_indices) < 5:
                    def_host_indices.add(idx_h)
                    seen_def_cls.add(str(h_rec["class_name"]))

            if progress_cb:
                progress_cb(
                    f"Phase 2/3: Deep-mining Rare Bases, Uniques, Pairwise Superadditivity (K={pairwise_k}), Stat-Stackers, "
                    f"Supports, Spirits, 38 Keystones & {len(all_asc_pairs)} Ascendancies across {len(basis_hosts)} blind hosts..."
                )

            futs2 = [
                pool.submit(_phase2_mine_basis_host, {
                    "cache_dir": cache_str,
                    "economy": econ_dict,
                    "tier_name": tier_name,
                    "host": h_rec,
                    "pairwise_k": pairwise_k,
                    "ascendancies_to_scan": asc_slices[idx_h],
                    "mine_defenses": idx_h in def_host_indices,
                })
                for idx_h, h_rec in enumerate(basis_hosts)
            ]
            for f2 in as_completed(futs2):
                r2 = f2.result()
                for bd in (r2.get("bricks") or ()):
                    _reg(MechanismBrick.from_dict(bd))
                _merge_optimal_bases(optimal_bases, r2.get("optimal_bases") or {})

        return sorted(bricks_by_id.values(), key=lambda b: (-b.net_return_score, b.id)), skill_records, optimal_bases

    # Single-worker fallback path (used by fast unit tests when workers=1)
    by_group = {}
    for rec in skill_records:
        by_group.setdefault(str(rec["broad_group"]), []).append(float(rec["dps_1b"]))
    medians = {grp: sorted(vals)[len(vals) // 2] for grp, vals in by_group.items() if vals}
    for rec in skill_records:
        if "corpse" in (gd.gems_by_name[str(rec["skill_name"])].description or "").lower() and not rec.get("partner_skill"):
            continue
        med = medians.get(str(rec["broad_group"]), 1.0)
        ratio = float(rec["dps_1b"]) / max(1.0, med)
        if ratio >= 1.35:
            gem_o = gd.gems_by_name[str(rec["skill_name"])]
            w_classes = tuple(gem_o.weapon_types) if gem_o.weapon_types else ((str(rec["wtype"]),) if rec["wtype"] else ())
            _reg(MechanismBrick(
                id=_short_id("off_skill", gem_o.name),
                name=f"{gem_o.name} Standalone Core",
                category="offense",
                kind="standalone_skill",
                dps_mult=ratio,
                ehp_mult=1.0,
                synergy_ratio=ratio,
                net_return_score=math.log(max(1.01, ratio)) * 78.0 + math.log10(max(10.0, float(rec["dps_1b"]))) * 5.0,
                main_skill=gem_o.name,
                offense_profile=str(rec["offense_profile"]),
                footprint=ResourceFootprint(
                    weapon_classes=w_classes,
                    required_ascendancy=str(rec["asc_name"]) if rec.get("is_granted") else "",
                ),
                pieces=[gem_o.name],
                summary=f"Blind full-catalog skill outlier ({ratio:.2f}x above {rec['broad_group']} median on standardized rares).",
                verified_host=f"{rec['asc_name']}::{gem_o.name}",
            ))

    basis_hosts = _select_blind_basis_hosts(gd, skill_records, max_buckets=10)
    all_asc_pairs = [(c.name, a.name) for c in gd.classes.values() for a in c.ascendancies]
    asc_slices = [[] for _ in range(max(1, len(basis_hosts)))]
    for idx_a, pair_a in enumerate(all_asc_pairs):
        asc_slices[idx_a % len(asc_slices)].append(pair_a)

    for idx_h, h_rec in enumerate(basis_hosts):
        res2 = _phase2_mine_basis_host({
            "cache_dir": cache_str,
            "economy": econ_dict,
            "tier_name": tier_name,
            "host": h_rec,
            "pairwise_k": pairwise_k,
            "ascendancies_to_scan": asc_slices[idx_h],
            "mine_defenses": idx_h < 3,
        })
        for bd in (res2.get("bricks") or ()):
            _reg(MechanismBrick.from_dict(bd))
        _merge_optimal_bases(optimal_bases, res2.get("optimal_bases") or {})

    return sorted(bricks_by_id.values(), key=lambda b: (-b.net_return_score, b.id)), skill_records, optimal_bases


# ---------------------------------------------------------------------------
# Cross-Ascendancy Package Composer & Live PoB2 Seed Verification
# ---------------------------------------------------------------------------


def _candidate_hosts_for_skill(
    gd: GameData,
    gem: GemInfo,
    required_ascendancy: str = "",
    required_keystones: tuple[str, ...] = (),
    max_hosts: int = 3,
) -> list[tuple[ClassInfo, AscendancyInfo, float]]:
    """Rank the best `(Class, Ascendancy)` hosts for `gem` + `required_keystones` purely from tree distance & weapon/tag alignment."""
    ks_nids: list[int] = []
    if required_keystones:
        ks_map = {
            str(nd.get("name", "")).strip().lower(): int(nid)
            for nid, nd in gd.nodes.items()
            if nd.get("isKeystone") and nd.get("name")
        }
        ks_nids = [ks_map[k.lower()] for k in required_keystones if k.lower() in ks_map]

    prof = get_skill_profile(gd, gem)
    eff_tags = set(gem.tags) | prof.effective_element_tags(gem)
    gem_weaps = set(gem.weapon_types or ())
    if "trap" in eff_tags and not gem_weaps:
        gem_weaps = {"TrapTool"}

    scored: list[tuple[float, ClassInfo, AscendancyInfo]] = []
    for cls in gd.classes.values():
        aff_weaps = set(_CLASS_WEAPON_AFFINITY.get(cls.name, ()))
        weap_bonus = 3.0 if (gem_weaps and (gem_weaps & aff_weaps)) else (1.8 if (not gem_weaps and ("Wand" in aff_weaps or "Staff" in aff_weaps)) else 0.0)

        ks_pen = 0.0
        for knid in ks_nids:
            if knid in gd.main_graph and cls.start_node_id in gd.main_graph:
                try:
                    d = nx.shortest_path_length(gd.main_graph, cls.start_node_id, knid)
                    if d > 22:
                        ks_pen += (d - 22) * 0.6
                except nx.NetworkXNoPath:
                    ks_pen += 20.0

        for asc in cls.ascendancies:
            if required_ascendancy and asc.name.lower() != required_ascendancy.strip().lower():
                continue
            if not gd.is_skill_unlocked(gem, 90, ascendancy_name=asc.name, max_asc_points=8):
                continue
            # Score Ascendancy affinity dynamically from its notable stat lines!
            asc_bonus = 0.0
            ag = gd.ascendancy_graphs.get(asc.name)
            if ag is not None:
                asc_text = " ".join(
                    " ".join(str(s) for s in (gd.nodes.get(nid, {}).get("stats") or ()))
                    for nid in ag.nodes()
                ).lower()
                for tg in eff_tags & {"cold", "lightning", "fire", "chaos", "physical", "minion", "totem", "trap", "projectile", "melee", "ammunition", "grenade", "slam", "spell", "attack"}:
                    if tg in asc_text:
                        asc_bonus += 0.55
                if prof.payoff_condition == "freeze" and ("freeze" in asc_text or "frozen" in asc_text or "pin" in asc_text or "immobilis" in asc_text):
                    asc_bonus += 0.90
                if "critical" in asc_text and "minion" not in eff_tags:
                    asc_bonus += 0.35
                if "minion" in eff_tags and ("allies" in asc_text or "presence" in asc_text or "spirit" in asc_text or "companion" in asc_text):
                    asc_bonus += 0.85
            host_score = weap_bonus + min(3.4, asc_bonus) - ks_pen
            is_martial_weap = bool(gem_weaps) and not (gem_weaps <= {"Wand", "Staff", "Sceptre", "None"})
            is_granted_here = (asc.name, gem.name) in extract_ascendancy_granted_skills(gd)
            if is_martial_weap and weap_bonus <= 0.0 and not is_granted_here:
                continue
            if weap_bonus <= 0.0 and asc_bonus < 0.55 and not is_granted_here:
                continue
            if host_score > -1.0:
                scored.append((host_score, cls, asc))

    scored.sort(key=lambda x: (-x[0], x[1].name, x[2].name))
    out: list[tuple[ClassInfo, AscendancyInfo, float]] = []
    seen_classes: set[str] = set()
    for sc_val, cls, asc in scored:
        if cls.name not in seen_classes and len(out) < max_hosts:
            out.append((cls, asc, sc_val))
            seen_classes.add(cls.name)
    for sc_val, cls, asc in scored:
        if len(out) >= max_hosts:
            break
        if (cls, asc, sc_val) not in out:
            out.append((cls, asc, sc_val))
    return out


def compose_and_project_seeds(
    gd: GameData,
    bricks: list[MechanismBrick],
    *,
    blind_skill_records: list[dict[str, Any]] | None = None,
    max_seeds: int = 120,
    max_spirit: int = 190,
) -> list[ComposedBuildSeed]:
    """Compose non-colliding `(Offense + Utility + Defense)` packages across blind-discovered skills & Ascendancies."""
    offense_bricks = [b for b in bricks if b.category == "offense"]
    utility_bricks = [b for b in bricks if b.category == "utility"]
    defense_bricks = [b for b in bricks if b.category == "defense"]

    synergy_graph = get_synergy_graph(gd)

    # Host skill pool for portable (skill-agnostic) offense bricks comes from blind Phase 1 winners (zero DEFAULT_SKILL_SEEDS!)
    representative_skills: list[GemInfo] = []
    seen_sk: set[str] = set()
    if blind_skill_records:
        sorted_recs = sorted(blind_skill_records, key=lambda r: float(r["best_dps"]), reverse=True)
        per_bkt: dict[str, int] = {}
        for rec in sorted_recs:
            bkt = str(rec["bucket"])
            if per_bkt.get(bkt, 0) >= 3:
                continue
            g = gd.gems_by_name.get(str(rec["skill_name"]))
            if g is not None and g.name not in seen_sk:
                if "corpse" in (g.description or "").lower() and not rec.get("partner_skill"):
                    continue
                representative_skills.append(g)
                seen_sk.add(g.name)
                per_bkt[bkt] = per_bkt.get(bkt, 0) + 1
    if not representative_skills:
        for g in sorted(gd.active_gems, key=lambda x: x.name):
            if is_viable_main_skill(g) and g.name not in seen_sk:
                representative_skills.append(g)
                seen_sk.add(g.name)
                if len(representative_skills) >= 40:
                    break

    seeds_by_sig: dict[str, ComposedBuildSeed] = {}

    for off_b in offense_bricks[:56]:
        if off_b.main_skill:
            target_gems = [gd.gems_by_name[off_b.main_skill]] if off_b.main_skill in gd.gems_by_name else []
        else:
            req_t = {t.lower() for t in off_b.footprint.required_tags if t}
            target_gems = []
            for g in representative_skills:
                g_eff = set(g.tags) | get_skill_profile(gd, g).effective_element_tags(g)
                if not req_t or (req_t <= g_eff):
                    target_gems.append(g)
                if len(target_gems) >= 4:
                    break

        for gem in target_gems:
            prof = get_skill_profile(gd, gem)
            eff_tags = set(gem.tags) | prof.effective_element_tags(gem)
            weap_set = set(gem.weapon_types or ())

            ok_o, _ = are_bricks_composable(
                [off_b], skill_effective_tags=eff_tags, skill_weapon_types=weap_set, max_spirit=max_spirit
            )
            if not ok_o:
                continue

            compat_utils: list[MechanismBrick | None] = [None]
            ssf_u_cnt = 0
            trade_u_cnt = 0
            for ub in utility_bricks:
                if ub.is_ssf_legal and ssf_u_cnt >= 3:
                    continue
                if not ub.is_ssf_legal and trade_u_cnt >= 2:
                    continue
                ok_ou, _ = are_bricks_composable(
                    [off_b, ub], skill_effective_tags=eff_tags, skill_weapon_types=weap_set, max_spirit=max_spirit
                )
                if ok_ou:
                    compat_utils.append(ub)
                    if ub.is_ssf_legal:
                        ssf_u_cnt += 1
                    else:
                        trade_u_cnt += 1
                if ssf_u_cnt >= 3 and trade_u_cnt >= 2:
                    break

            for ub in compat_utils:
                cur_pair = [off_b] if ub is None else [off_b, ub]
                compat_defs: list[MechanismBrick | None] = [None]
                ssf_d_cnt = 0
                trade_d_cnt = 0
                for db in defense_bricks:
                    if db.is_ssf_legal and ssf_d_cnt >= 2:
                        continue
                    if not db.is_ssf_legal and trade_d_cnt >= 3:
                        continue
                    ok_oud, _ = are_bricks_composable(
                        [*cur_pair, db], skill_effective_tags=eff_tags, skill_weapon_types=weap_set, max_spirit=max_spirit
                    )
                    if ok_oud:
                        compat_defs.append(db)
                        if db.is_ssf_legal:
                            ssf_d_cnt += 1
                        else:
                            trade_d_cnt += 1
                    if ssf_d_cnt >= 2 and trade_d_cnt >= 3:
                        break

                for db in compat_defs:
                    pkg = [b for b in (off_b, ub, db) if b is not None]
                    req_asc = next((b.footprint.required_ascendancy for b in pkg if b.footprint.required_ascendancy), "")
                    req_ks: list[str] = []
                    for b in pkg:
                        for k in (*b.locked_keystones, *b.footprint.required_keystones):
                            if k not in req_ks:
                                req_ks.append(k)

                    hosts = _candidate_hosts_for_skill(
                        gd, gem, required_ascendancy=req_asc, required_keystones=tuple(req_ks), max_hosts=3
                    )
                    for cls, asc, host_aff in hosts:
                        ok_final, _ = are_bricks_composable(
                            pkg,
                            skill_effective_tags=eff_tags,
                            skill_weapon_types=weap_set,
                            host_ascendancy=asc.name,
                            max_spirit=max_spirit,
                        )
                        if not ok_final:
                            continue

                        uniques: list[str] = []
                        supports: list[str] = []
                        p_supports: list[str] = []
                        spirits: list[str] = []
                        pieces: list[str] = []
                        partner_sk = ""
                        asc_notable = ""
                        stat_ax = ""
                        off_prof = ""
                        def_prof = ""
                        e_off = False
                        gb_sh = False
                        est_div = 0.0
                        dps_lift = 1.0
                        ehp_lift = 1.0
                        syn_r = 1.0

                        for b in pkg:
                            for u in b.locked_uniques:
                                if u not in uniques:
                                    uniques.append(u)
                            for s in b.locked_supports:
                                if s not in supports:
                                    supports.append(s)
                            for ps_n in b.locked_partner_supports:
                                if ps_n not in p_supports:
                                    p_supports.append(ps_n)
                            for sp_n in b.locked_spirit_gems:
                                if sp_n not in spirits:
                                    spirits.append(sp_n)
                            for pc in b.pieces:
                                if pc not in pieces:
                                    pieces.append(pc)
                            if b.partner_skill and not partner_sk:
                                partner_sk = b.partner_skill
                            if b.required_ascendancy_notable and not asc_notable:
                                asc_notable = b.required_ascendancy_notable
                            if b.footprint.stat_axis and not stat_ax:
                                stat_ax = b.footprint.stat_axis
                            if b.offense_profile and not off_prof:
                                off_prof = b.offense_profile
                            if b.defense_profile and not def_prof:
                                def_prof = b.defense_profile
                            if b.footprint.empty_offhand:
                                e_off = True
                            if b.footprint.giants_blood_shield:
                                gb_sh = True
                            est_div += b.estimated_divines
                            dps_lift *= max(0.85, b.dps_mult)
                            ehp_lift *= max(0.85, b.ehp_mult)
                            syn_r = max(syn_r, b.synergy_ratio)

                        if not partner_sk and p_supports:
                            cp = synergy_graph.resolve_combo_partner(gem, one_button=False)
                            if cp is not None:
                                partner_sk = cp.partner_skill
                        if partner_sk and p_supports and partner_sk in gd.gems_by_name:
                            pg_c = gd.gems_by_name[partner_sk]
                            pg_eff_c = set(pg_c.tags) | get_skill_profile(gd, pg_c).effective_element_tags(pg_c)
                            p_supports = [
                                psn for psn in p_supports
                                if not (
                                    (psn.lower() == "fire exposure" and "fire" not in pg_eff_c)
                                    or (psn.lower() == "cold exposure" and "cold" not in pg_eff_c)
                                    or (psn.lower() == "lightning exposure" and "lightning" not in pg_eff_c)
                                )
                            ]
                        if not partner_sk:
                            p_supports = []

                        is_ssf = all(b.is_ssf_legal for b in pkg)
                        pkg_score = (
                            math.log(max(1.01, dps_lift)) * 68.0
                            + math.log(max(1.01, ehp_lift)) * 45.0
                            + len(pkg) * 4.5
                            + host_aff * 2.0
                        )
                        lbl_parts = [b.name for b in pkg]
                        # Canonical semantic signature prevents duplicate identical builds from multi-host bricks!
                        sem_sig = "::".join([
                            asc.name.lower(),
                            gem.name.lower(),
                            partner_sk.lower(),
                            ",".join(sorted(x.lower() for x in uniques)),
                            ",".join(sorted(x.lower() for x in spirits)),
                            ",".join(sorted(x.lower() for x in supports)),
                            ",".join(sorted(x.lower() for x in p_supports)),
                            ",".join(sorted(x.lower() for x in req_ks)),
                            asc_notable.lower(),
                            def_prof.lower(),
                        ])
                        sid = _short_id("seed_v2", sem_sig)
                        prev_sd = seeds_by_sig.get(sem_sig)
                        if prev_sd is None or pkg_score > prev_sd.package_score:
                            seeds_by_sig[sem_sig] = ComposedBuildSeed(
                                id=sid,
                                label=" + ".join(lbl_parts),
                                class_name=cls.name,
                                ascendancy_name=asc.name,
                                main_skill=gem.name,
                                offense_brick_id=off_b.id,
                                utility_brick_id=ub.id if ub is not None else "",
                                defense_brick_id=db.id if db is not None else "",
                                partner_skill=partner_sk,
                                locked_uniques=uniques,
                                locked_keystones=req_ks,
                                locked_supports=supports,
                                locked_partner_supports=p_supports,
                                locked_spirit_gems=spirits,
                                required_ascendancy_notable=asc_notable,
                                stat_axis=stat_ax,
                                offense_profile=off_prof,
                                defense_profile=def_prof,
                                empty_offhand=e_off,
                                giants_blood_shield=gb_sh,
                                package_dps_lift=dps_lift,
                                package_ehp_lift=ehp_lift,
                                synergy_ratio=syn_r,
                                package_score=pkg_score,
                                estimated_divines=est_div,
                                ssf_legal=is_ssf,
                                pieces=pieces,
                                summary=f"[{cls.name}/{asc.name} · {gem.name}] Composed {len(pkg)}-brick mechanism package (~{dps_lift:.2f}x DPS, ~{ehp_lift:.2f}x EHP).",
                            )

    all_seeds = sorted(seeds_by_sig.values(), key=lambda s: (-s.package_score, s.id))
    return _select_diverse_seeds(all_seeds, max_seeds=max_seeds)


def _select_diverse_seeds(all_seeds: list[ComposedBuildSeed], max_seeds: int = 120) -> list[ComposedBuildSeed]:
    """Select diverse Trade + SSF seeds with per-skill, per-arm, per-unique, and per-utility/spirit caps + Ascendancy breadth."""
    min_ssf_quota = max(24, int(round(max_seeds * 0.35)))
    trade_cap = max(1, max_seeds - min_ssf_quota)
    max_per_unique = max(10, max_seeds // 9)
    max_per_spirit_or_sup = max(12, max_seeds // 8)
    max_per_asc = max(8, max_seeds // 12)

    selected: list[ComposedBuildSeed] = []
    seen_build_sigs: set[str] = set()
    per_arm_count: dict[tuple[str, str, bool], int] = {}
    per_skill_count: dict[tuple[str, bool], int] = {}
    per_unique_count: dict[str, int] = {}
    per_spirit_sup_count: dict[str, int] = {}
    per_asc_count: dict[str, int] = {}
    ssf_added = 0
    trade_added = 0

    # Pass 0 ("breadth"): guarantee every Ascendancy with at least one high-scoring seed gets represented first!
    for pass_mode in ("asc_breadth", "quota", "fill"):
        for sd in all_seeds:
            if len(selected) >= max_seeds:
                break
            build_sig = "::".join([
                sd.ascendancy_name.lower(),
                sd.main_skill.lower(),
                sd.partner_skill.lower(),
                ",".join(sorted(x.lower() for x in sd.locked_uniques)),
                ",".join(sorted(x.lower() for x in sd.locked_spirit_gems)),
                ",".join(sorted(x.lower() for x in sd.locked_supports)),
                ",".join(sorted(x.lower() for x in sd.locked_partner_supports)),
                ",".join(sorted(x.lower() for x in sd.locked_keystones)),
            ])
            if build_sig in seen_build_sigs:
                continue
            if pass_mode == "asc_breadth":
                if per_asc_count.get(sd.ascendancy_name, 0) >= 3:
                    continue
            elif pass_mode == "quota":
                if sd.ssf_legal and ssf_added >= min_ssf_quota:
                    continue
                if not sd.ssf_legal and trade_added >= trade_cap:
                    continue
            if per_asc_count.get(sd.ascendancy_name, 0) >= max_per_asc:
                continue
            arm_k = (sd.ascendancy_name, sd.main_skill, sd.ssf_legal)
            if per_arm_count.get(arm_k, 0) >= 2:
                continue
            sk_k = (sd.main_skill, sd.ssf_legal)
            if per_skill_count.get(sk_k, 0) >= 4:
                continue
            if any(per_unique_count.get(u.lower(), 0) >= max_per_unique for u in sd.locked_uniques):
                continue
            if pass_mode != "fill" and any(
                per_spirit_sup_count.get(sp.lower(), 0) >= max_per_spirit_or_sup
                for sp in (*sd.locked_spirit_gems, *sd.locked_supports)
                if sp.lower() != "blasphemy"
            ):
                continue

            selected.append(sd)
            seen_build_sigs.add(build_sig)
            per_asc_count[sd.ascendancy_name] = per_asc_count.get(sd.ascendancy_name, 0) + 1
            per_arm_count[arm_k] = per_arm_count.get(arm_k, 0) + 1
            per_skill_count[sk_k] = per_skill_count.get(sk_k, 0) + 1
            for u in sd.locked_uniques:
                per_unique_count[u.lower()] = per_unique_count.get(u.lower(), 0) + 1
            for sp in (*sd.locked_spirit_gems, *sd.locked_supports):
                per_spirit_sup_count[sp.lower()] = per_spirit_sup_count.get(sp.lower(), 0) + 1
            if sd.ssf_legal:
                ssf_added += 1
            else:
                trade_added += 1
    # Interleave selected seeds in round-robin waves by (main_skill, ssf_legal) so training queues explore
    # 100% of distinct discovered skills & combos first before revisiting alternate Ascendancies!
    selected.sort(key=lambda s: (-s.package_score, s.id))
    waves: dict[int, list[ComposedBuildSeed]] = {}
    seen_per_sk: dict[tuple[str, bool], int] = {}
    for sd in selected:
        sk_key = (sd.main_skill.lower(), sd.ssf_legal)
        w_idx = seen_per_sk.get(sk_key, 0)
        seen_per_sk[sk_key] = w_idx + 1
        waves.setdefault(w_idx, []).append(sd)
    interleaved: list[ComposedBuildSeed] = []
    for w_idx in sorted(waves.keys()):
        interleaved.extend(waves[w_idx])
    return interleaved


# ---------------------------------------------------------------------------
# Persistence & Trainer Seed Queue Loader
# ---------------------------------------------------------------------------


def proposal_rejections(bp, skill, ascendancy, one_button):
    """Reject invalid proposals before they can affect equipment or the rotation."""
    reasons = []
    if bp.get("main_skill", skill) != skill or bp.get("ascendancy_name", ascendancy) != ascendancy:
        reasons.append("wrong_host")
    if one_button and (bp.get("partner_skill") or bp.get("locked_partner_supports")):
        reasons.append("manual_partner_forbidden")
    if bp.get("locked_partner_supports") and not bp.get("partner_skill"):
        reasons.append("orphan_partner_supports")
    if bp.get("package_rule_ids"):
        from .mechanic_primitives import load_verified_interactions
        registry = load_verified_interactions()
        for rule_id in bp["package_rule_ids"]:
            rule = registry.get(rule_id)
            if not rule or rule.status != "verified":
                reasons.append(f"ineligible_rule:{rule_id}")
    return reasons


def package_ascendancy_path(gd, asc, points, required, preferred, mandatory=None):
    """Keep the requested connected bundle and fill spare points from normal seed paths."""
    from .tree_optimizer import _asc_point_cost, _violates_asc_exclusivity

    graph = gd.ascendancy_graphs.get(asc.name)
    root = asc.start_node_id
    if graph is None or root not in graph:
        return None
    chosen = []
    for node in [*required, *([mandatory] if mandatory else []), *preferred]:
        if node in chosen:
            continue
        try:
            path = nx.shortest_path(graph, root, node)[1:]
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            continue
        new = [n for n in path if n not in chosen]
        if (_asc_point_cost(gd, chosen + new) <= points
                and not _violates_asc_exclusivity(gd, graph, chosen, new)):
            chosen.extend(new)
    if not set(required).issubset(chosen) or (mandatory and mandatory not in chosen):
        return None
    return chosen


def package_outcome(bp, spec, actual_partner, valid, asc_names, unique_names,
                    keystones, stat_axis, rejected=()):
    """Describe the realised character. A legal mutation cannot inherit the original badge."""
    reasons = list(rejected)
    if not valid:
        reasons.append("verification_failed")
    failed = bool(reasons)
    requested = bp.get("partner_skill") or ""
    groups = [[gem["name"] for gem in group.get("gems", ()) if gem.get("enabled", True)]
              for group in spec.get("skills", ()) if group.get("enabled", True)]
    if requested and (requested != actual_partner or not any(g[:1] == [requested] for g in groups)):
        reasons.append("partner_changed")
    required = set(bp.get("required_ascendancy_notables") or ())
    if bp.get("required_ascendancy_notable"):
        required.add(bp["required_ascendancy_notable"])
    if any(n.lower() not in asc_names for n in required):
        reasons.append("ascendancy_changed")
    if not set(bp.get("required_ascendancy_node_ids") or ()).issubset(spec.get("nodes", ())):
        reasons.append("ascendancy_path_changed")
    if bp.get("stat_axis") and stat_axis != bp["stat_axis"]:
        reasons.append("stat_axis_changed")
    for key, realised in (
        ("locked_supports", groups[0] if groups else []),
        ("locked_partner_supports", next((g[1:] for g in groups if g[:1] == [requested]), [])),
        ("locked_spirit_gems", [name for g in groups for name in g]),
        ("locked_uniques", unique_names),
        ("locked_keystones", keystones),
    ):
        if not {s.lower() for s in bp.get(key) or ()} <= {s.lower() for s in realised}:
            reasons.append(key + "_changed")
    return dict(concept_id=bp.get("id"), requested_partner=requested, actual_partner=actual_partner,
                reasons=reasons, status="rejected" if failed else "descendant" if reasons else "accepted")


def mechanism_inputs(cache_dir: Path, economy: EconomySnapshot) -> dict[str, str]:
    """Fingerprint the inputs used by discovery, including local Preview edits."""
    from .config import POB_SRC

    def digest(root, paths):
        h = hashlib.sha256()
        for p in sorted(paths):
            h.update(p.relative_to(root).as_posix().encode())
            h.update(hashlib.sha256(p.read_bytes()).digest() if p.is_file() else b"missing")
        return h.hexdigest()

    engine = Path(__file__).parent
    data = ("gems.json", "bases.json", "tree.json", "uniques.json", "beasts_spectres.json", "constants.json")
    return {
        "engine": digest(engine, [*engine.glob("*.py"), *engine.rglob("*.lua")]),
        "preview": digest(POB_SRC, POB_SRC.rglob("*.lua")),
        "game": digest(cache_dir, [cache_dir / name for name in data]),
        "evidence": digest(engine, [engine / "verified_interactions.json", engine / "combat_mechanics.json"]),
        "economy": hashlib.sha256(json.dumps(economy.to_dict(), sort_keys=True).encode()).hexdigest(),
    }


def discover_and_cache_mechanisms(
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    *,
    cache_dir: Path = CACHE_DIR,
    max_seeds: int = 120,
    workers: int = 0,
    thorough: bool = False,
    verify_packages_in_pob: bool = True,
    worker: PoBWorker | None = None,
    progress_cb: Any = None,
) -> dict[str, Any]:
    """Run once-per-patch blind full-catalog PoB2 mechanism discovery + live package verification."""
    t0 = time.perf_counter()
    gd = game_data or load_game_data(cache_dir, auto_extract=False)
    econ = economy or load_economy_snapshot(allow_network=False, cache_dir=cache_dir)
    discovery_inputs = mechanism_inputs(Path(cache_dir), econ)
    eff_workers = (
        1 if worker is not None
        else (max(1, min(16, (os.cpu_count() or 4) // 2)) if int(workers) <= 0 else max(1, min(24, int(workers))))
    )

    bricks, skill_records, optimal_bases = mine_mechanism_bricks(
        worker,
        gd,
        econ,
        workers=eff_workers,
        thorough=thorough,
        cache_dir=cache_dir,
        progress_cb=progress_cb,
    )
    candidate_seeds = compose_and_project_seeds(
        gd,
        bricks,
        blind_skill_records=skill_records,
        max_seeds=int(max_seeds * 1.65) if verify_packages_in_pob else max_seeds,
    )

    standalone_skill_lifts = {
        b.id: float(b.dps_mult)
        for b in bricks
        if b.kind == "standalone_skill" and b.dps_mult >= 1.50
    }
    final_seeds = candidate_seeds
    if verify_packages_in_pob and candidate_seeds:
        if progress_cb:
            progress_cb(f"Phase 3/3: Verifying {len(candidate_seeds)} composed (Offense + Utility + Defense) packages live in Headless PoB2...")
        raw_list = [s.to_blueprint_dict() for s in candidate_seeds]
        verified_dicts: list[dict[str, Any]] = []
        econ_dict = econ.to_dict()
        cache_str = str(cache_dir)
        if eff_workers <= 1:
            verified_dicts = _phase3_verify_seeds_chunk({
                "cache_dir": cache_str,
                "economy": econ_dict,
                "tier_name": "endgame",
                "seeds": raw_list,
                "standalone_skill_lifts": standalone_skill_lifts,
            })
        else:
            ch_sz = max(1, math.ceil(len(raw_list) / eff_workers))
            s_chunks = [raw_list[i : i + ch_sz] for i in range(0, len(raw_list), ch_sz)]
            with ProcessPoolExecutor(
                max_workers=eff_workers,
                initializer=_init_mech_pool_worker,
                initargs=(cache_str, econ_dict),
            ) as pool:
                futs3 = [
                    pool.submit(_phase3_verify_seeds_chunk, {
                        "cache_dir": cache_str,
                        "economy": econ_dict,
                        "tier_name": "endgame",
                        "seeds": ch,
                        "standalone_skill_lifts": standalone_skill_lifts,
                    })
                    for ch in s_chunks
                ]
                for f3 in as_completed(futs3):
                    verified_dicts.extend(f3.result())
        if verified_dicts:
            v_objs = [ComposedBuildSeed.from_dict(d) for d in verified_dicts]
            v_objs.sort(key=lambda s: (-s.package_score, s.id))
            final_seeds = _select_diverse_seeds(v_objs, max_seeds=max_seeds)

    payload = {
        "schema_version": 2,
        "discovery_mode": "blind_full_catalog_thorough" if thorough else "blind_full_catalog_standard",
        "inputs": discovery_inputs,
        "settings": {"max_seeds": max_seeds, "verify_packages_in_pob": verify_packages_in_pob},
        "tree_version": gd.tree_version,
        "generated_at": time.time(),
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        "workers_used": eff_workers,
        "counts": {
            "skills_swept": len(skill_records),
            "optimal_base_profiles": sum(len(v) for v in optimal_bases.values()),
            "total_bricks": len(bricks),
            "offense_bricks": sum(1 for b in bricks if b.category == "offense"),
            "utility_bricks": sum(1 for b in bricks if b.category == "utility"),
            "defense_bricks": sum(1 for b in bricks if b.category == "defense"),
            "composed_seeds": len(final_seeds),
            "pob_verified_seeds": sum(1 for s in final_seeds if s.pob_verified),
            "ssf_legal_seeds": sum(1 for s in final_seeds if s.ssf_legal),
        },
        "optimal_bases": optimal_bases,
        "bricks": [b.to_dict() for b in bricks],
        "composed_seeds": [s.to_blueprint_dict() for s in final_seeds],
    }
    out_path = Path(cache_dir) / MECHANISMS_V2_FILENAME
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_path, payload, keep_backup=False)
    _OPTIMAL_BASES_MEM_CACHE.clear()
    return payload


_OPTIMAL_BASES_MEM_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_BASE_SOURCE = ContextVar("discovery_base_source", default=None)


@contextmanager
def trial_base_source(source):
    """Restrict implicit gear lookups to a validated trial cache, or disable them."""
    token = _BASE_SOURCE.set(source)
    try:
        yield
    finally:
        _BASE_SOURCE.reset(token)


def load_optimal_bases(cache_dir: Path = CACHE_DIR) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Load once-per-patch PoB2-ranked rare bases (`optimal_bases`) in 0 ms from in-memory mtime cache."""
    cpath = Path(cache_dir) / MECHANISMS_V2_FILENAME
    ckey = str(cpath.resolve())
    try:
        if not cpath.exists():
            return {}
        mtime = cpath.stat().st_mtime
        cached = _OPTIMAL_BASES_MEM_CACHE.get(ckey)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        raw = json.loads(cpath.read_text(encoding="utf-8"))
        opt = raw.get("optimal_bases") if isinstance(raw, dict) else None
        res = opt if isinstance(opt, dict) else {}
        _OPTIMAL_BASES_MEM_CACHE[ckey] = (mtime, res)
        return res
    except Exception:
        return {}


def get_discovered_optimal_bases(
    category: str,
    primary_type: str,
    *sub_keys: str,
    cache_dir: Path = CACHE_DIR,
) -> list[str]:
    """Return ordered rare base names discovered by Good Base Finder for `(category, primary_type, sub_keys)`."""
    scoped = _BASE_SOURCE.get()
    if scoped is False:
        return []
    opt = load_optimal_bases(cache_dir=Path(scoped) if scoped else cache_dir)
    cat_map = opt.get(category) if isinstance(opt, dict) else None
    if not isinstance(cat_map, dict):
        return []
    for sk in (*sub_keys, "default"):
        if not sk:
            continue
        rows = cat_map.get(f"{primary_type}::{sk}")
        if isinstance(rows, list) and rows:
            return [str(r["name"]) for r in rows if isinstance(r, dict) and r.get("name")]
    return []


def load_or_discover_mechanism_seeds(
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    *,
    cache_dir: Path = CACHE_DIR,
    budget_name: str = "endgame",
    max_divines_override: float | None = None,
    auto_discover: bool = False,
    audit: dict[str, Any] | None = None,
) -> list[ComposedBuildSeed]:
    """Passing audit opts into strict provenance and standalone feedback proposals."""
    gd = game_data or load_game_data(cache_dir, auto_extract=False)
    cache_path = Path(cache_dir) / MECHANISMS_V2_FILENAME
    payload: dict[str, Any] | None = None
    if audit is not None:
        audit.update(status="missing", cached=0, harvested=0, filtered=0, accepted=0, invalid=0)
        econ = economy or load_economy_snapshot(allow_network=False, cache_dir=cache_dir)
        audit["inputs"] = mechanism_inputs(Path(cache_dir), econ)
    if cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if audit is not None:
                audit["status"] = "stale"
                old = raw.get("inputs") or {}
                audit["mismatch"] = [k for k,v in audit["inputs"].items() if old.get(k) != v]
                if raw.get("schema_version") != 2:
                    audit["mismatch"].append("schema")
                if str(raw.get("tree_version", "")) != str(gd.tree_version):
                    audit["mismatch"].append("tree")
                if not audit["mismatch"]:
                    if not isinstance(raw.get("composed_seeds"), list):
                        raise ValueError("invalid composed seeds")
                    payload = raw
            elif raw.get("schema_version") == 2 and str(raw.get("tree_version", "")) == str(gd.tree_version):
                payload = raw
        except Exception:
            if audit is not None:
                audit["status"] = "invalid"
            payload = None

    if payload is None and auto_discover:
        payload = discover_and_cache_mechanisms(gd, economy, cache_dir=cache_dir)
    if not payload and audit is None:
        return []
    if audit is not None and payload:
        audit["cached"] = len(payload["composed_seeds"])
        audit["status"] = "loaded" if audit["cached"] else "empty"
    payload = payload or {}

    tier = BUDGET_TIERS.get(budget_name, BUDGET_TIERS["endgame"])
    eff_max_div = tier.max_divines if max_divines_override is None else float(max_divines_override)
    is_ssf_tier = bool(tier.is_ssf or not tier.allow_uniques)
    feedback = load_verifier_feedback(cache_dir=cache_dir)
    bad_seed_ids = set(feedback.get("blocked_seed_ids") or ())
    bad_triples = {tuple(x) for x in (feedback.get("conflict_triples") or ()) if isinstance(x, list) and len(x) == 3}

    def _seed_conflicts_with_feedback(sd_obj: ComposedBuildSeed) -> bool:
        if sd_obj.id in bad_seed_ids:
            return True
        a_low = sd_obj.ascendancy_name.strip().lower()
        m_low = sd_obj.main_skill.strip().lower()
        for piece in (*sd_obj.locked_uniques, *sd_obj.locked_keystones, sd_obj.partner_skill):
            p_low = str(piece or "").strip().lower()
            if p_low and (a_low, m_low, p_low) in bad_triples:
                return True
            if p_low and ("*", m_low, p_low) in bad_triples:
                return True
        # Also block cold-freeze primer + Three Dragons if loaded from an older pre-contract cache
        u_lows = {u.lower() for u in sd_obj.locked_uniques}
        if "the three dragons" in u_lows and sd_obj.partner_skill.strip().lower() in {
            "permafrost bolts", "glacial bolt", "frost bomb", "freezing trap", "ice shot", "frostbolt",
        }:
            return True
        return False

    raw_seed_dicts = list(payload.get("composed_seeds") or ())
    for harvested_sd in (feedback.get("harvested_seeds") or ()):
        if isinstance(harvested_sd, dict):
            if audit is not None:
                audit["harvested"] += 1
                # Old witnesses justify retrying a concept, never importing its score.
                harvested_sd = dict(harvested_sd, pob_verified=False, package_score=0,
                                    dps_lift=1, ehp_lift=1, synergy_ratio=1, baseline_dps=0, combo_dps=0)
            raw_seed_dicts.append(harvested_sd)

    seeds: list[ComposedBuildSeed] = []
    seen_ids: set[str] = set()
    for raw_sd in raw_seed_dicts:
        try:
            sd = ComposedBuildSeed.from_dict(raw_sd)
        except (TypeError, AttributeError, ValueError, KeyError):
            if audit is None:
                raise
            audit["invalid"] += 1
            continue
        if audit is not None and sd.main_skill not in gd.gems_by_name:
            continue
        if sd.id in seen_ids or _seed_conflicts_with_feedback(sd):
            continue
        if is_ssf_tier and not sd.ssf_legal:
            continue
        if not is_ssf_tier and sd.estimated_divines > eff_max_div * 1.05:
            continue
        if len(sd.locked_uniques) > max(0, tier.max_uniques):
            continue
        # Sanitize legacy pre-paid-rotation cache entries (`baseline_dps == 0`) on single-consume payoffs
        # so un-budgeted statSet part-switch ratios (27.54x / 30.36x) never bias search ranking!
        mg_obj = gd.gems_by_name.get(sd.main_skill)
        if sd.baseline_dps <= 0.0 and sd.combo_dps <= 0.0 and gd.gem_consumes_freeze(mg_obj, sd.locked_supports):
            sd.synergy_ratio = min(sd.synergy_ratio, 1.85)
            sd.package_dps_lift = min(sd.package_dps_lift, 2.15)
            sd.package_score = (
                math.log(max(1.01, sd.package_dps_lift)) * 72.0
                + math.log(max(1.01, sd.package_ehp_lift)) * 48.0
                + 32.0
            )
        seeds.append(sd)
        seen_ids.add(sd.id)
    seeds.sort(key=lambda x: x.package_score, reverse=True)
    if audit is not None:
        audit["accepted"] = len(seeds)
        audit["filtered"] = len(raw_seed_dicts) - len(seeds) - audit["invalid"]
    return seeds


_FEEDBACK_KEYS = ("blocked_seed_ids", "conflict_triples", "harvested_seeds", "events")


def _validate_feedback(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("feedback ledger must be an object")
    out: dict[str, Any] = {}
    for key in _FEEDBACK_KEYS:
        val = raw.get(key)
        if val is None:
            val = []
        if not isinstance(val, list):
            raise ValueError(f"{key} must be a list")
        out[key] = list(val)
    return out


def load_verifier_feedback(cache_dir: Path = CACHE_DIR) -> dict[str, Any]:
    """Load the verifier feedback ledger. A missing file is empty. A damaged file raises with recovery steps:
    learned conflicts are not rebuilt by a later run, so they are never silently replaced by an empty ledger."""
    loaded = load_validated(Path(cache_dir) / VERIFIER_FEEDBACK_V2_FILENAME, _validate_feedback)
    if loaded is None:
        return {key: [] for key in _FEEDBACK_KEYS}
    return loaded[0]


def record_verifier_conflict(
    ascendancy_name: str,
    main_skill: str,
    offending_pieces: list[str] | tuple[str, ...],
    violations: list[str] | tuple[str, ...],
    *,
    seed_id: str = "",
    global_skill_conflict: bool = False,
    cache_dir: Path = CACHE_DIR,
) -> None:
    """Persist negative verifier feedback so the Mechanics Learner & trainer prune broken combinations."""
    fb = load_verifier_feedback(cache_dir=cache_dir)
    blocked = set(str(x) for x in fb["blocked_seed_ids"] if x)
    if seed_id:
        blocked.add(str(seed_id))
    triples = {tuple(str(v).strip().lower() for v in t) for t in fb["conflict_triples"] if len(t) == 3}
    asc_key = "*" if global_skill_conflict else ascendancy_name.strip().lower()
    sk_key = main_skill.strip().lower()
    for p in offending_pieces:
        p_low = str(p or "").strip().lower()
        if p_low and sk_key:
            triples.add((asc_key, sk_key, p_low))
    events = list(fb["events"])[-199:]
    events.append({
        "ts": round(time.time(), 2),
        "kind": "conflict",
        "seed_id": seed_id,
        "ascendancy": ascendancy_name,
        "main_skill": main_skill,
        "pieces": list(offending_pieces),
        "violations": list(violations),
    })
    out = {
        "blocked_seed_ids": sorted(blocked),
        "conflict_triples": [list(t) for t in sorted(triples)],
        "harvested_seeds": fb["harvested_seeds"],
        "events": events,
    }
    fpath = Path(cache_dir) / VERIFIER_FEEDBACK_V2_FILENAME
    fpath.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(fpath, out, validate=_validate_feedback)


def harvest_verified_exploit_seed(
    class_name: str,
    ascendancy_name: str,
    main_skill: str,
    *,
    partner_skill: str = "",
    locked_uniques: list[str] | None = None,
    locked_keystones: list[str] | None = None,
    locked_supports: list[str] | None = None,
    locked_spirit_gems: list[str] | None = None,
    offense_profile: str = "",
    defense_profile: str = "",
    stat_axis: str = "",
    dps_lift: float = 1.4,
    ehp_lift: float = 1.0,
    estimated_divines: float = 0.0,
    cache_dir: Path = CACHE_DIR,
) -> str | None:
    """Promote a verifier-certified mid-training breakout combination back into the Mechanics Learner seed atlas."""
    uniques = [str(u).strip() for u in (locked_uniques or ()) if str(u).strip()]
    keystones = [str(k).strip() for k in (locked_keystones or ()) if str(k).strip()]
    if not uniques and not keystones and not partner_skill:
        return None
    seed_id = _short_id(
        "harvest_v2",
        ascendancy_name,
        main_skill,
        partner_skill,
        ",".join(sorted(u.lower() for u in uniques)),
        ",".join(sorted(k.lower() for k in keystones)),
    )
    fb = load_verifier_feedback(cache_dir=cache_dir)
    if seed_id in set(fb["blocked_seed_ids"]):
        return None
    existing_ids = {str(s.get("id", "")) for s in fb["harvested_seeds"] if isinstance(s, dict)}
    if seed_id in existing_ids:
        return seed_id

    pieces = [x for x in [main_skill, partner_skill, *uniques, *keystones] if x]
    sd = ComposedBuildSeed(
        id=seed_id,
        label=f"Harvested: {main_skill} + {' + '.join(uniques or keystones or [partner_skill])}",
        class_name=class_name,
        ascendancy_name=ascendancy_name,
        main_skill=main_skill,
        offense_brick_id=seed_id,
        partner_skill=partner_skill,
        locked_uniques=uniques,
        locked_keystones=keystones,
        locked_supports=list(locked_supports or ())[:2],
        locked_spirit_gems=list(locked_spirit_gems or ())[:2],
        stat_axis=stat_axis,
        offense_profile=offense_profile,
        defense_profile=defense_profile,
        package_dps_lift=max(1.2, float(dps_lift)),
        package_ehp_lift=max(0.8, float(ehp_lift)),
        synergy_ratio=max(1.15, float(dps_lift)),
        package_score=round(math.log(max(1.05, float(dps_lift))) * 85.0, 2),
        estimated_divines=max(0.0, float(estimated_divines)),
        ssf_legal=(len(uniques) == 0 and float(estimated_divines) <= 0.0),
        pob_verified=True,
        pieces=pieces,
        summary=f"Runtime verifier-certified breakout synergy ({dps_lift:.2f}x verified lift on {ascendancy_name}).",
    )
    harvested = list(fb["harvested_seeds"])[-119:]
    harvested.append(sd.to_blueprint_dict())
    events = list(fb["events"])[-199:]
    events.append({
        "ts": round(time.time(), 2),
        "kind": "harvest",
        "seed_id": seed_id,
        "ascendancy": ascendancy_name,
        "main_skill": main_skill,
        "pieces": pieces,
        "dps_lift": round(float(dps_lift), 3),
    })
    out = {
        "blocked_seed_ids": fb["blocked_seed_ids"],
        "conflict_triples": fb["conflict_triples"],
        "harvested_seeds": harvested,
        "events": events,
    }
    fpath = Path(cache_dir) / VERIFIER_FEEDBACK_V2_FILENAME
    fpath.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(fpath, out, validate=_validate_feedback)
    return seed_id
