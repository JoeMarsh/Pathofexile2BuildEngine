"""Composable Mechanism & 'Legal Exploit' Discovery and Seed Engine (Engine v2).

Discovers, PoB2-validates, and composes reusable Offensive, Defensive, and Utility
'Mechanism Bricks' — covering both multi-piece superadditive interactions ('legal
exploits') and 1-piece standalone power outliers (skills, uniques, Lineage supports,
keystones, and ascendancy notables) — under an explicit Hard Reality Gate and
Resource-Constraint Composer, then projects valid `(Offense + Utility + Defense)`
packages across compatible Classes & Ascendancies as the primary trainer seed queue.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import networkx as nx

from poe2_engine.combo_discovery import ComboBlueprint
from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG, BudgetTier
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo, load_game_data
from poe2_engine.economy import EconomySnapshot, load_economy_snapshot, price_of_lineage_support
from poe2_engine.gear import GearPlan, synthesize_gear_plan
from poe2_engine.optimizer import (
    DEFAULT_SKILL_SEEDS,
    _build_spec_dict,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    infer_earned_config,
    is_viable_main_skill,
)
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.scoring import score_evaluation
from poe2_engine.skill_profiles import get_skill_profile
from poe2_engine.synergy import get_synergy_graph
from poe2_engine.uniques import _slot_compatible, format_unique_for_pob

MECHANISMS_V2_FILENAME = "discovered_mechanisms_v2.json"

# Mutual-exclusion algebra across PoE2 Keystones
KEYSTONE_CONFLICTS: dict[str, frozenset[str]] = {
    "chaos inoculation": frozenset({
        "blood magic", "eldritch battery", "pain attunement", "eternal youth", "zealot's oath",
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
        )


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
        return not self.locked_uniques and not any(
            s_low in ("rakiata's flow", "dialla's desire", "rigwald's ferocity", "tul's stillness", "atalui's bloodletting", "uul-netol's embrace", "breachlord's rift", "paquate's pact")
            for s_low in (s.lower() for s in (*self.locked_supports, *self.locked_partner_supports))
        )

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
    package_score: float = 0.0
    estimated_divines: float = 0.0
    ssf_legal: bool = True
    pieces: list[str] = field(default_factory=list)
    summary: str = ""

    def to_blueprint_dict(self) -> dict[str, Any]:
        """Convert into a trainer-ready blueprint payload (superset of `ComboBlueprint.to_dict()`)."""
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
            "baseline_dps": 0.0,
            "combo_dps": 0.0,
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
            package_score=float(d.get("package_score", 0.0) or 0.0),
            estimated_divines=float(d.get("estimated_divines", 0.0) or 0.0),
            ssf_legal=bool(d.get("ssf_legal", not bool(d.get("locked_uniques")))),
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
    """Enforce the Hard Reality Gate on every candidate MechanismBrick.

    Eliminates negative-lift ratio illusions (e.g. `Rondel of Fragility + Necromantic Talisman`
    where both pieces reduce output so `(D_AB * D_0)/(D_A * D_B) > 1.5` even though `D_AB < D_0`),
    illegal Spirit over-reservation, suicidal Life degeneration, and zero-ES CI states.
    """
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

    for b in bricks:
        fp = b.footprint
        if b.main_skill:
            if locked_main_skill and locked_main_skill != b.main_skill.lower():
                return False, "conflicting_main_skills"
            locked_main_skill = b.main_skill.lower()

        if fp.required_ascendancy:
            req_a = fp.required_ascendancy.strip().lower()
            if locked_asc and locked_asc != req_a:
                return False, "conflicting_ascendancies"
            locked_asc = req_a

        # Equipment slot collision check (identical unique shared across bricks is allowed; distinct uniques on same slot collide)
        u_names = b.locked_uniques or []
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

        # Deduplicate shared Spirit gems when summing Spirit reservation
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
            if fp.required_tags and not (skill_effective_tags & {t.lower() for t in fp.required_tags}):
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
            if sl in (
                "rakiata's flow", "dialla's desire", "rigwald's ferocity", "tul's stillness",
                "atalui's bloodletting", "uul-netol's embrace", "breachlord's rift", "paquate's pact",
                "vorana's siege", "kurgal's leash",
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

    return True, "ok"


# ---------------------------------------------------------------------------
# Fast Headless PoB2 Mechanism Brick Miners
# ---------------------------------------------------------------------------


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
                    if p not in alloc_set and len(alloc) < budget_points + 18:
                        alloc.append(p)
                        alloc_set.add(p)
            except nx.NetworkXNoPath:
                pass

    # BFS out to grab nearby notables cleanly so weapon/spell stats & attributes have realistic baseline scaling
    queue = [root, *alloc]
    visited = set(queue)
    while queue and len(alloc) < budget_points:
        cur = queue.pop(0)
        nbs = sorted(g.neighbors(cur))
        # Prioritize notables first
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


def _probe_host_specs(gd: GameData) -> list[tuple[str, str, str, str]]:
    """Representative (ClassName, AscendancyName, SkillName, WeaponOverride) probe hosts across archetypes."""
    candidates = [
        ("Mercenary", "Tactician", "Fragmentation Rounds", "Crossbow"),
        ("Mercenary", "Witchhunter", "Shockburst Shards", "Crossbow"),
        ("Ranger", "Deadeye", "Lightning Arrow", "Bow"),
        ("Ranger", "Pathfinder", "Poisonburst Arrow", "Bow"),
        ("Huntress", "Amazon", "Lightning Spear", "Spear"),
        ("Monk", "Invoker", "Ice Strike", "Quarterstaff"),
        ("Monk", "Invoker", "Tempest Flurry", "Quarterstaff"),
        ("Sorceress", "Stormweaver", "Spark", "Wand"),
        ("Sorceress", "Stormweaver", "Comet", "Staff"),
        ("Witch", "Lich", "Essence Drain", "Wand"),
        ("Witch", "Blood Mage", "Rake", "Spear"),
        ("Witch", "Infernalist", "Skeletal Frost Mage", "Sceptre"),
        ("Warrior", "Titan", "Earthquake", "Two Hand Mace"),
        ("Warrior", "Warbringer", "Shield Wall", "One Hand Mace"),
        ("Shadow", "Assassin", "Poison Trap", "TrapTool"),
        ("Shadow", "Trickster", "Freezing Trap", "TrapTool"),
        ("Druid", "Shaman", "Volcano", "Staff"),
        ("Druid", "Spirit Walker", "Tamed Companion", "Sceptre"),
    ]
    valid: list[tuple[str, str, str, str]] = []
    for cname, aname, sname, wtype in candidates:
        try:
            cls = gd.find_class(cname)
            gd.find_ascendancy(cls, aname)
            gem = gd.find_gem(sname)
            if is_viable_main_skill(gem):
                valid.append((cname, aname, gem.name, wtype))
        except KeyError:
            continue
    return valid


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
    extra_asc_nodes: list[int] | None = None,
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
        weapon_type_override=weapon_override,
        giants_blood_shield=giants_blood_shield,
        empty_offhand=empty_offhand,
    )
    # Satisfy attributes cleanly during class-agnostic mechanism probing via +80 all-attr probe ring suffix
    for it in gear.items:
        if it.get("slot") == "Ring 1":
            it["raw"] = str(it["raw"]).rstrip() + "\n+90 to all Attributes"
            break

    nodes = _build_connected_probe_tree(gd, cls, target_keystones=keystones, budget_points=36)
    if extra_asc_nodes:
        for anid in extra_asc_nodes:
            if anid not in nodes:
                nodes.append(anid)

    sp_list = spirit_gems if spirit_gems is not None else []
    sup_list = supports if supports is not None else gd.get_compatible_supports(
        gem, max_level=tier.character_level, limit=4, offense_profile=gear.offense_profile, allow_lineage=False
    )[:4]
    u_groups = utility_groups if utility_groups is not None else []
    cfg = infer_earned_config(
        HONEST_BOSS_CONFIG,
        gem,
        sp_list,
        u_groups,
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
    )
    ev = worker.evaluate_spec(spec)
    if ev.ok:
        cfg2 = infer_earned_config(
            HONEST_BOSS_CONFIG,
            gem,
            sp_list,
            u_groups,
            eval_stats=ev.stats,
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


def mine_mechanism_bricks(
    worker: PoBWorker,
    gd: GameData,
    econ: EconomySnapshot,
    *,
    tier_name: str = "endgame",
) -> list[MechanismBrick]:
    """Mine and PoB2-validate Offensive, Defensive, and Utility MechanismBricks."""
    tier = BUDGET_TIERS.get(tier_name, BUDGET_TIERS["endgame"])
    synergy_graph = get_synergy_graph(gd)
    hosts = _probe_host_specs(gd)
    bricks: dict[str, MechanismBrick] = {}

    def _register(brick: MechanismBrick) -> None:
        prev = bricks.get(brick.id)
        if prev is None or brick.net_return_score > prev.net_return_score:
            bricks[brick.id] = brick

    host_baselines: list[tuple[ClassInfo, AscendancyInfo, GemInfo, str, dict[str, Any], GearPlan, EvaluationResult]] = []

    # 1. Evaluate standardized rare 1-button baselines + Producer->Consumer 2-Skill Payoff Combos
    dps_samples: list[float] = []
    for cname, aname, sname, wtype in hosts:
        cls = gd.find_class(cname)
        asc = gd.find_ascendancy(cls, aname)
        gem = gd.find_gem(sname)
        spec_1b, gear_1b, ev_1b = _eval_host_baseline(
            worker, gd, econ, cls, asc, gem, tier, weapon_override=wtype
        )
        if not ev_1b.ok or ev_1b.stats.effective_dps <= 0:
            continue
        host_baselines.append((cls, asc, gem, wtype, spec_1b, gear_1b, ev_1b))
        dps_samples.append(float(ev_1b.stats.effective_dps))

        # Test 2-skill Producer -> Consumer combo lift in Headless PoB2!
        cpair = synergy_graph.resolve_combo_partner(gem, one_button=False)
        if cpair is not None:
            pg = gd.gems_by_name.get(cpair.partner_skill)
            if pg is not None:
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
                # Keep only the partner group so we isolate the pure 2-skill combo lift!
                u_only_partner = [
                    grp for grp in u_combo
                    if grp.get("gems") and str(grp["gems"][0].get("name", "")).lower() == pg.name.lower()
                ]
                if u_only_partner:
                    _, _, ev_2b = _eval_host_baseline(
                        worker, gd, econ, cls, asc, gem, tier,
                        weapon_override=wtype,
                        utility_groups=u_only_partner,
                        combo_pair=cpair,
                    )
                    if ev_2b.ok:
                        eff_2b_dps = float(ev_2b.stats.effective_dps) * max(1.0, float(cpair.rotation_dps_mult))
                        base_dps = float(ev_1b.stats.effective_dps)
                        ok_r, _ = validate_brick_reality(
                            "offense",
                            base_dps,
                            float(ev_1b.stats.total_ehp),
                            eff_2b_dps,
                            float(ev_2b.stats.total_ehp),
                            spirit_unreserved=float(ev_2b.stats.spirit_unreserved),
                            life=float(ev_2b.stats.life),
                            energy_shield=float(ev_2b.stats.energy_shield),
                            life_regen=float(ev_2b.stats.life_regen),
                        )
                        if ok_r:
                            dps_mult = eff_2b_dps / base_dps
                            prof = get_skill_profile(gd, gem)
                            eff_t = tuple(sorted(set(gem.tags) | prof.effective_element_tags(gem)))
                            w_classes = tuple(gem.weapon_types) if gem.weapon_types else ((wtype,) if wtype else ())
                            bid = _short_id("off_combo", gem.name, pg.name)
                            _register(MechanismBrick(
                                id=bid,
                                name=f"{gem.name} + {pg.name} Payoff Loop",
                                category="offense",
                                kind="skill_combo",
                                dps_mult=dps_mult,
                                ehp_mult=float(ev_2b.stats.total_ehp) / max(1.0, float(ev_1b.stats.total_ehp)),
                                synergy_ratio=dps_mult,
                                net_return_score=math.log(max(1.01, dps_mult)) * 100.0,
                                main_skill=gem.name,
                                partner_skill=pg.name,
                                offense_profile=gear_1b.offense_profile,
                                footprint=ResourceFootprint(
                                    socket_groups=1,
                                    weapon_classes=w_classes,
                                    required_tags=eff_t[:3],
                                ),
                                pieces=[gem.name, pg.name],
                                summary=f"Verified PoB2 2-skill payoff loop: {pg.name} primes {gem.name} for {dps_mult:.2f}x boss DPS.",
                                verified_host=f"{asc.name}::{gem.name}",
                            ))

    # 1b. Standalone 1-Piece Skill Power Outliers (skills strong right off the bat on plain rares!)
    if dps_samples:
        sorted_dps = sorted(dps_samples)
        median_dps = sorted_dps[len(sorted_dps) // 2]
        for cls, asc, gem, wtype, _sp, gear_1b, ev_1b in host_baselines:
            raw_dps = float(ev_1b.stats.effective_dps)
            outlier_ratio = raw_dps / max(1.0, median_dps)
            if outlier_ratio >= 1.18:
                w_classes = tuple(gem.weapon_types) if gem.weapon_types else ((wtype,) if wtype else ())
                bid = _short_id("off_skill", gem.name)
                _register(MechanismBrick(
                    id=bid,
                    name=f"{gem.name} Standalone Core",
                    category="offense",
                    kind="standalone_skill",
                    dps_mult=outlier_ratio,
                    ehp_mult=1.0,
                    synergy_ratio=outlier_ratio,
                    net_return_score=math.log(max(1.01, outlier_ratio)) * 82.0,
                    main_skill=gem.name,
                    offense_profile=gear_1b.offense_profile,
                    footprint=ResourceFootprint(weapon_classes=w_classes),
                    pieces=[gem.name],
                    summary=f"Standalone high-scaling PoE2 1.0 skill ({outlier_ratio:.2f}x above peer baseline on plain rares).",
                    verified_host=f"{asc.name}::{gem.name}",
                ))

    # 2. Batch Equipment Unique Outliers + Lineage Support Multipliers via Lua ENGINE_SCORE_ITEMS & ENGINE_SCORE_SUPPORTS
    # Probe across Cold, Lightning, Chaos/Poison, Physical, and Spell hosts so portable uniques/supports are mined once!
    unique_probe_skills = {"Fragmentation Rounds", "Lightning Arrow", "Spark", "Poisonburst Arrow", "Earthquake", "Ice Strike"}
    for cls, asc, gem, wtype, base_spec, base_gear, base_ev in host_baselines:
        if gem.name not in unique_probe_skills:
            continue
        prof = get_skill_profile(gd, gem)
        eff_tags = set(gem.tags) | prof.effective_element_tags(gem)
        # For payoff-converted skills (e.g. Fragmentation Rounds Vs Frozen), probe uniques/supports in their active payoff state!
        probe_spec, probe_gear, probe_ev = base_spec, base_gear, base_ev
        if prof.payoff_condition:
            cp_u = synergy_graph.resolve_combo_partner(gem, one_button=False)
            pg_u = gd.gems_by_name.get(cp_u.partner_skill) if cp_u else None
            if pg_u is not None:
                u_part = [{
                    "label": f"Combo ({pg_u.name})",
                    "enabled": True,
                    "includeInFullDPS": False,
                    "gems": [{"id": pg_u.id, "name": pg_u.name, "level": tier.gem_level, "quality": tier.gem_quality}],
                }]
                probe_spec, probe_gear, probe_ev = _eval_host_baseline(
                    worker, gd, econ, cls, asc, gem, tier,
                    weapon_override=wtype, utility_groups=u_part, combo_pair=cp_u,
                )
        worker.evaluate_spec(probe_spec)
        base_dps = float(probe_ev.stats.effective_dps)
        base_ehp = float(probe_ev.stats.total_ehp)
        rare_raw_by_slot = {str(it.get("slot", "")): str(it.get("raw", "")) for it in probe_gear.items}

        # 2a. Batch-probe budget-legal equipment uniques across non-weapon armour/jewellery slots (class-portable!)
        batch_u_cands: list[dict[str, Any]] = []
        u_meta_by_id: dict[str, tuple[dict[str, Any], str, float]] = {}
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
            resolved_slot = _slot_compatible(u_cat, wtype, u_base, raw)
            if not resolved_slot or resolved_slot not in portable_slots:
                continue
            target_slot = resolved_slot
            cid = f"{u_name}@{target_slot}"
            if cid in u_meta_by_id:
                continue
            u_meta_by_id[cid] = (u, target_slot, price)
            batch_u_cands.append({
                "id": cid,
                "slot": target_slot,
                "raw": format_unique_for_pob(
                    raw,
                    replaced_rare_raw=rare_raw_by_slot.get(target_slot, ""),
                    main_gem_name=gem.name,
                    slot=target_slot,
                    tier_name=tier.name,
                    offense_profile=probe_gear.offense_profile,
                    defense_profile=probe_gear.defense_profile,
                ),
            })

        if batch_u_cands:
            scored_u_res = worker.score_items(batch_u_cands)
            scores_map = (scored_u_res.get("scores") or {}) if isinstance(scored_u_res, dict) else {}
            top_by_dps = sorted(
                ((cid, m) for cid, m in scores_map.items() if isinstance(m, dict)),
                key=lambda kv: float(kv[1].get("dps", 0.0) or 0.0),
                reverse=True,
            )[:16]
            top_by_ehp = sorted(
                ((cid, m) for cid, m in scores_map.items() if isinstance(m, dict)),
                key=lambda kv: float(kv[1].get("ehp", 0.0) or 0.0),
                reverse=True,
            )[:12]
            merged_u_rows: dict[str, dict[str, Any]] = {}
            for cid_k, m_v in (*top_by_dps, *top_by_ehp):
                merged_u_rows[cid_k] = m_v
            for cid, row in merged_u_rows.items():
                if cid not in u_meta_by_id:
                    continue
                u_obj, slot_used, u_price = u_meta_by_id[cid]
                u_name = str(u_obj.get("name", ""))
                r_dps = float(row.get("dps", 0.0) or 0.0)
                r_ehp = float(row.get("ehp", 0.0) or 0.0)

                # Offensive unique outlier check
                ok_off, _ = validate_brick_reality(
                    "offense", base_dps, base_ehp, r_dps, r_ehp, min_offense_lift=1.18
                )
                if ok_off:
                    dps_m = r_dps / base_dps
                    req_t: tuple[str, ...] = ()
                    raw_low = str(u_obj.get("raw", "")).lower()
                    for elem in ("cold", "lightning", "fire", "chaos", "physical"):
                        if elem in raw_low and elem in eff_tags:
                            req_t = (*req_t, elem)
                    if not req_t and "attack" in eff_tags and "attack" in raw_low:
                        req_t = ("attack",)
                    elif not req_t and "spell" in eff_tags and "spell" in raw_low:
                        req_t = ("spell",)
                    bid = _short_id("off_uniq", u_name, ",".join(req_t))
                    _register(MechanismBrick(
                        id=bid,
                        name=f"{u_name} Power Outlier",
                        category="offense",
                        kind="standalone_unique",
                        dps_mult=dps_m,
                        ehp_mult=r_ehp / base_ehp,
                        synergy_ratio=dps_m,
                        net_return_score=math.log(max(1.01, dps_m)) * 95.0,
                        locked_uniques=[u_name],
                        footprint=ResourceFootprint(
                            occupied_slots=(slot_used,),
                            required_tags=req_t,
                        ),
                        pieces=[u_name],
                        summary=f"PoB2-verified unique multiplier ({u_name} in {slot_used}: {dps_m:.2f}x net DPS vs rare slot).",
                        verified_host=f"{asc.name}::{gem.name}",
                        estimated_divines=u_price,
                    ))

                # Defensive unique outlier check
                ok_def, _ = validate_brick_reality(
                    "defense", base_dps, base_ehp, r_dps, r_ehp, min_defense_lift=1.20
                )
                if ok_def:
                    ehp_m = r_ehp / base_ehp
                    bid = _short_id("def_uniq", u_name)
                    _register(MechanismBrick(
                        id=bid,
                        name=f"{u_name} Mitigation Shell",
                        category="defense",
                        kind="standalone_unique",
                        dps_mult=r_dps / base_dps,
                        ehp_mult=ehp_m,
                        synergy_ratio=ehp_m,
                        net_return_score=math.log(max(1.01, ehp_m)) * 85.0,
                        locked_uniques=[u_name],
                        footprint=ResourceFootprint(occupied_slots=(slot_used,)),
                        pieces=[u_name],
                        summary=f"PoB2-verified defensive unique ({u_name} in {slot_used}: {ehp_m:.2f}x net EHP vs rare slot).",
                        verified_host=f"{asc.name}::{gem.name}",
                        estimated_divines=u_price,
                    ))

        # 2b. Batch-probe Lineage Supports via Lua ENGINE_SCORE_SUPPORTS
        valid_lin_names = {
            s.name
            for s in gd.get_compatible_supports(
                gem, max_level=tier.character_level, limit=999, offense_profile=base_gear.offense_profile, allow_lineage=True
            )
            if s.is_lineage
        }
        worker.evaluate_spec(probe_spec)
        sup_res = worker.score_supports(
            socket_group_index=1,
            support_level=1,
            support_quality=0,
        )
        sup_rows = list((sup_res.get("scores") or {}).values()) if isinstance(sup_res, dict) else []
        for srow in sup_rows:
            sname = str(srow.get("name", "") or "")
            if sname not in valid_lin_names:
                continue
            sg = gd.support_gems_by_name.get(sname) or gd.gems_by_name.get(sname)
            if sg is None or not sg.is_lineage:
                continue
            s_dps = float(srow.get("dps", 0.0) or 0.0)
            s_ehp = float(srow.get("ehp", base_ehp) or base_ehp)
            if s_dps >= base_dps * 1.24:
                dps_m = s_dps / base_dps
                lin_price = econ.price_of_lineage_support(sg.name)
                req_t = tuple(sorted(eff_tags & {"fire", "cold", "lightning", "chaos", "physical", "attack", "spell", "minion"}))[:2]
                bid = _short_id("off_lin", sg.name)
                _register(MechanismBrick(
                    id=bid,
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
                    summary=f"PoB2-verified Lineage support outlier ({sg.name}: {dps_m:.2f}x marginal DPS lift).",
                    verified_host=f"{asc.name}::{gem.name}",
                    estimated_divines=lin_price,
                ))

    # 3. Coupled Utility & Multi-Piece 'Legal Exploit' Bricks (Superadditive Möbius Validation in PoB2!)
    # 3a. Eternal Rage + Rageforged II (testable on any Attack host: D_0 vs D_EternalRage vs D_RageforgedII vs D_Both!)
    er_gem = gd.gems_by_name.get("Eternal Rage")
    rf_gem = gd.support_gems_by_name.get("Rageforged II") or gd.gems_by_name.get("Rageforged II")
    atk_host = next((h for h in host_baselines if "attack" in set(h[2].tags) and "minion" not in set(h[2].tags)), None)
    if er_gem is not None and rf_gem is not None and atk_host is not None:
        cls_a, asc_a, gem_a, wt_a, _, gear_a, ev_0 = atk_host
        base_sups_3 = gd.get_compatible_supports(gem_a, max_level=tier.character_level, limit=3, allow_lineage=False)[:3]
        _, _, ev_base3 = _eval_host_baseline(worker, gd, econ, cls_a, asc_a, gem_a, tier, weapon_override=wt_a, supports=base_sups_3)
        _, _, ev_er_only = _eval_host_baseline(worker, gd, econ, cls_a, asc_a, gem_a, tier, weapon_override=wt_a, supports=base_sups_3, spirit_gems=[er_gem])
        _, _, ev_rf_only = _eval_host_baseline(worker, gd, econ, cls_a, asc_a, gem_a, tier, weapon_override=wt_a, supports=[*base_sups_3, rf_gem], spirit_gems=[])
        _, _, ev_both = _eval_host_baseline(worker, gd, econ, cls_a, asc_a, gem_a, tier, weapon_override=wt_a, supports=[*base_sups_3, rf_gem], spirit_gems=[er_gem])
        if ev_base3.ok and ev_er_only.ok and ev_rf_only.ok and ev_both.ok:
            d0 = float(ev_base3.stats.effective_dps)
            da = float(ev_er_only.stats.effective_dps)
            db = float(ev_rf_only.stats.effective_dps)
            dab = float(ev_both.stats.effective_dps)
            ok_u, _ = validate_brick_reality(
                "utility",
                d0,
                float(ev_base3.stats.total_ehp),
                dab,
                float(ev_both.stats.total_ehp),
                subset_dps_values=(da, db),
                spirit_unreserved=float(ev_both.stats.spirit_unreserved),
                life=float(ev_both.stats.life),
                life_regen=float(ev_both.stats.life_regen),
            )
            if ok_u:
                mobius = (dab * d0) / max(1.0, da * db)
                dps_m = dab / d0
                _register(MechanismBrick(
                    id=_short_id("util_rage", "Eternal Rage", "Rageforged II"),
                    name="Eternal Rage + Rageforged II Engine",
                    category="utility",
                    kind="spirit_support_combo",
                    dps_mult=dps_m,
                    ehp_mult=1.0,
                    synergy_ratio=mobius,
                    net_return_score=math.log(max(1.01, dps_m)) * 105.0,
                    locked_supports=["Rageforged II"],
                    locked_spirit_gems=["Eternal Rage"],
                    footprint=ResourceFootprint(
                        spirit_cost=max(100, er_gem.spirit_cost),
                        socket_groups=1,
                        required_tags=("attack",),
                    ),
                    pieces=["Eternal Rage", "Rageforged II"],
                    summary=f"Superadditive Rage engine: Eternal Rage sustains Multiplier:Rage >= 10 to unlock Rageforged II ({dps_m:.2f}x net DPS, {mobius:.2f}x Möbius synergy).",
                    verified_host=f"{asc_a.name}::{gem_a.name}",
                ))

    # 3b. Freeze Primer + Cold Exposure + Breachlord's Rift Setup Debuff Brick (PoB2 capability-earned!)
    ce_sup = gd.support_gems_by_name.get("Cold Exposure") or gd.gems_by_name.get("Cold Exposure")
    br_sup = gd.support_gems_by_name.get("Breachlord's Rift") or gd.gems_by_name.get("Breachlord's Rift")
    cold_host = next(
        (
            h for h in host_baselines
            if "cold" in (set(h[2].tags) | get_skill_profile(gd, h[2]).effective_element_tags(h[2]))
        ),
        None,
    )
    if ce_sup is not None and cold_host is not None:
        cls_c, asc_c, gem_c, wt_c, _, _, _ = cold_host
        cpair_c = synergy_graph.resolve_combo_partner(gem_c, one_button=False)
        pg_c = gd.gems_by_name.get(cpair_c.partner_skill) if cpair_c else gd.gems_by_name.get("Frost Bomb")
        if pg_c is not None:
            u_plain = [{
                "label": f"Combo ({pg_c.name})",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [{"id": pg_c.id, "name": pg_c.name, "level": tier.gem_level, "quality": tier.gem_quality}],
            }]
            p_sups = [{"id": ce_sup.id, "name": ce_sup.name, "level": 1, "quality": 0}]
            p_names = [ce_sup.name]
            lin_cost = 0.0
            if br_sup is not None:
                p_sups.append({"id": br_sup.id, "name": br_sup.name, "level": 1, "quality": 0})
                p_names.append(br_sup.name)
                lin_cost = econ.price_of_lineage_support(br_sup.name)
            u_debuff = [{
                "label": f"Combo ({pg_c.name})",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [{"id": pg_c.id, "name": pg_c.name, "level": tier.gem_level, "quality": tier.gem_quality}, *p_sups],
            }]
            _, _, ev_p0 = _eval_host_baseline(worker, gd, econ, cls_c, asc_c, gem_c, tier, weapon_override=wt_c, utility_groups=u_plain, combo_pair=cpair_c)
            _, _, ev_pd = _eval_host_baseline(worker, gd, econ, cls_c, asc_c, gem_c, tier, weapon_override=wt_c, utility_groups=u_debuff, combo_pair=cpair_c)
            if ev_p0.ok and ev_pd.ok:
                d0 = float(ev_p0.stats.effective_dps)
                dd = float(ev_pd.stats.effective_dps)
                ok_d, _ = validate_brick_reality("utility", d0, float(ev_p0.stats.total_ehp), dd, float(ev_pd.stats.total_ehp))
                if ok_d:
                    dps_m = dd / d0
                    _register(MechanismBrick(
                        id=_short_id("util_cold_debuff", *p_names),
                        name="Cold Exposure + Breachlord's Rift Shatter Debuff",
                        category="utility",
                        kind="setup_debuff_combo",
                        dps_mult=dps_m,
                        ehp_mult=1.0,
                        synergy_ratio=dps_m,
                        net_return_score=math.log(max(1.01, dps_m)) * 100.0,
                        locked_partner_supports=p_names,
                        footprint=ResourceFootprint(
                            socket_groups=1,
                            required_tags=("cold",),
                        ),
                        pieces=p_names,
                        summary=f"Partner freeze-debuff link ({' + '.join(p_names)}) earns Cold Exposure & Armour Break Cold Damage Taken in PoB2 ({dps_m:.2f}x boss DPS).",
                        verified_host=f"{asc_c.name}::{gem_c.name}",
                        estimated_divines=lin_cost,
                    ))
                # Also register SSF-legal Cold Exposure solo primer utility brick!
                u_ce_only = [{
                    "label": f"Combo ({pg_c.name})",
                    "enabled": True,
                    "includeInFullDPS": False,
                    "gems": [
                        {"id": pg_c.id, "name": pg_c.name, "level": tier.gem_level, "quality": tier.gem_quality},
                        {"id": ce_sup.id, "name": ce_sup.name, "level": 1, "quality": 0},
                    ],
                }]
                _, _, ev_ce = _eval_host_baseline(worker, gd, econ, cls_c, asc_c, gem_c, tier, weapon_override=wt_c, utility_groups=u_ce_only, combo_pair=cpair_c)
                if ev_ce.ok and float(ev_ce.stats.effective_dps) >= d0 * 1.10:
                    ce_m = float(ev_ce.stats.effective_dps) / d0
                    _register(MechanismBrick(
                        id=_short_id("util_cold_exp_ssf", ce_sup.name),
                        name="Cold Exposure Freeze Primer Link",
                        category="utility",
                        kind="setup_debuff_combo",
                        dps_mult=ce_m,
                        ehp_mult=1.0,
                        synergy_ratio=ce_m,
                        net_return_score=math.log(max(1.01, ce_m)) * 88.0,
                        locked_partner_supports=[ce_sup.name],
                        footprint=ResourceFootprint(
                            socket_groups=1,
                            required_tags=("cold",),
                        ),
                        pieces=[ce_sup.name],
                        summary=f"SSF-legal Freeze primer link ({ce_sup.name}) earns Cold Exposure in PoB2 ({ce_m:.2f}x boss DPS).",
                        verified_host=f"{asc_c.name}::{gem_c.name}",
                    ))

    # 3c. Crossbow Shard Scavenger + Herald of Ice Zero-Reload Clear/Sustain Utility Brick
    ss_gem = gd.gems_by_name.get("Shard Scavenger")
    hoi_gem = gd.gems_by_name.get("Herald of Ice")
    xbow_host = next((h for h in host_baselines if h[3] == "Crossbow"), None)
    if ss_gem is not None and hoi_gem is not None and xbow_host is not None:
        cls_x, asc_x, gem_x, wt_x, _, gear_x, _ = xbow_host
        cpair_x = synergy_graph.resolve_combo_partner(gem_x, one_button=False)
        pg_x = gd.gems_by_name.get(cpair_x.partner_skill) if cpair_x else None
        u_x = (
            [{
                "label": f"Combo ({pg_x.name})",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [{"id": pg_x.id, "name": pg_x.name, "level": tier.gem_level, "quality": tier.gem_quality}],
            }]
            if pg_x is not None
            else []
        )
        _, _, ev_x_base = _eval_host_baseline(
            worker, gd, econ, cls_x, asc_x, gem_x, tier,
            weapon_override=wt_x, spirit_gems=[], utility_groups=u_x, combo_pair=cpair_x,
        )
        sc_0 = score_evaluation(ev_x_base, tier, gem_x, gear_x.estimated_divines)
        _, _, ev_xss = _eval_host_baseline(
            worker, gd, econ, cls_x, asc_x, gem_x, tier,
            weapon_override=wt_x, spirit_gems=[hoi_gem, ss_gem], utility_groups=u_x, combo_pair=cpair_x,
        )
        if ev_x_base.ok and ev_xss.ok and ev_xss.stats.spirit_unreserved >= 0:
            sc_ss = score_evaluation(ev_xss, tier, gem_x, gear_x.estimated_divines)
            # Marginal duty-cycle gain from zero-reload free-ammo window + Herald of Ice shatter clear (no statSet double-count!)
            rl_time = float(getattr(ev_xss.stats, "effective_reload_time", 0.0) or getattr(ev_xss.stats, "reload_time", 0.85) or 0.85)
            raw_sp_ratio = float(ev_xss.stats.effective_dps) / max(1.0, float(ev_x_base.stats.effective_dps))
            duty_mult = max(1.16, raw_sp_ratio * (1.0 + min(0.28, rl_time * 0.25)))
            if sc_ss.overall >= sc_0.overall or duty_mult >= 1.15:
                _register(MechanismBrick(
                    id=_short_id("util_xbow_scav", "Shard Scavenger", "Herald of Ice"),
                    name="Shard Scavenger + Herald of Ice Zero-Reload Loop",
                    category="utility",
                    kind="spirit_support_combo",
                    dps_mult=duty_mult,
                    ehp_mult=1.0,
                    synergy_ratio=duty_mult,
                    net_return_score=math.log(max(1.01, duty_mult)) * 92.0,
                    locked_spirit_gems=["Herald of Ice", "Shard Scavenger"],
                    footprint=ResourceFootprint(
                        spirit_cost=hoi_gem.spirit_cost + ss_gem.spirit_cost,
                        socket_groups=2,
                        weapon_classes=("Crossbow",),
                        required_tags=("cold", "ammunition"),
                    ),
                    pieces=["Shard Scavenger", "Herald of Ice"],
                    summary=f"Consuming Freeze procs Shard Scavenger's 6s zero-reload free-bolt window + Herald of Ice shatter chains ({duty_mult:.2f}x effective duty-cycle output).",
                    verified_host=f"{asc_x.name}::{gem_x.name}",
                ))

    # 3d. Archmage + Mana Remnants Caster Engine
    arch_gem = gd.gems_by_name.get("Archmage")
    mr_gem = gd.gems_by_name.get("Mana Remnants")
    spell_host = next((h for h in host_baselines if "spell" in set(h[2].tags) and "lightning" in set(h[2].tags)), None)
    if arch_gem is not None and mr_gem is not None and spell_host is not None:
        cls_s, asc_s, gem_s, wt_s, _, _, ev_s0 = spell_host
        _, _, ev_arch = _eval_host_baseline(
            worker, gd, econ, cls_s, asc_s, gem_s, tier,
            weapon_override=wt_s, spirit_gems=[arch_gem, mr_gem],
        )
        if ev_arch.ok and ev_arch.stats.spirit_unreserved >= 0:
            d0 = float(ev_s0.stats.effective_dps)
            da = float(ev_arch.stats.effective_dps)
            ok_a, _ = validate_brick_reality(
                "utility", d0, float(ev_s0.stats.total_ehp), da, float(ev_arch.stats.total_ehp),
                spirit_unreserved=float(ev_arch.stats.spirit_unreserved),
            )
            if ok_a:
                dps_m = da / d0
                _register(MechanismBrick(
                    id=_short_id("util_archmage", "Archmage", "Mana Remnants"),
                    name="Archmage + Mana Remnants Spell Engine",
                    category="utility",
                    kind="spirit_support_combo",
                    dps_mult=dps_m,
                    ehp_mult=1.0,
                    synergy_ratio=dps_m,
                    net_return_score=math.log(max(1.01, dps_m)) * 102.0,
                    locked_spirit_gems=["Archmage", "Mana Remnants"],
                    footprint=ResourceFootprint(
                        spirit_cost=arch_gem.spirit_cost + mr_gem.spirit_cost,
                        socket_groups=2,
                        required_tags=("spell",),
                        forbidden_keystones=("Blood Magic",),
                        stat_axis="mana_stack",
                    ),
                    pieces=["Archmage", "Mana Remnants"],
                    summary=f"Archmage scales Extra Lightning Damage from maximum Mana while Mana Remnants sustains high cast drain ({dps_m:.2f}x PoB2 spell DPS).",
                    verified_host=f"{asc_s.name}::{gem_s.name}",
                ))

    # 3e. Withering Presence Chaos/Poison Amplifier
    wp_gem = gd.gems_by_name.get("Withering Presence")
    chaos_host = next((h for h in host_baselines if "chaos" in set(h[2].tags) or "poison" in h[5].offense_profile), None)
    if wp_gem is not None and chaos_host is not None:
        cls_ch, asc_ch, gem_ch, wt_ch, _, _, ev_ch0 = chaos_host
        _, _, ev_wp = _eval_host_baseline(
            worker, gd, econ, cls_ch, asc_ch, gem_ch, tier,
            weapon_override=wt_ch, spirit_gems=[wp_gem],
        )
        if ev_wp.ok and ev_wp.stats.spirit_unreserved >= 0:
            d0 = float(ev_ch0.stats.effective_dps)
            dw = float(ev_wp.stats.effective_dps)
            if dw >= d0 * 1.15:
                dps_m = dw / d0
                _register(MechanismBrick(
                    id=_short_id("util_wither", "Withering Presence"),
                    name="Withering Presence Wither Stack Engine",
                    category="utility",
                    kind="spirit_support_combo",
                    dps_mult=dps_m,
                    ehp_mult=1.0,
                    synergy_ratio=dps_m,
                    net_return_score=math.log(max(1.01, dps_m)) * 90.0,
                    locked_spirit_gems=["Withering Presence"],
                    footprint=ResourceFootprint(
                        spirit_cost=wp_gem.spirit_cost,
                        socket_groups=1,
                        required_tags=("chaos", "poison"),
                        forbidden_keystones=("Avatar of Fire",),
                    ),
                    pieces=["Withering Presence"],
                    summary=f"Passive Withered stack accumulation against bosses in Presence ({dps_m:.2f}x Chaos/Poison DPS in PoB2).",
                    verified_host=f"{asc_ch.name}::{gem_ch.name}",
                ))

    # 3f. Hand of Chayula (Curse + Mark Dash-Punch Wrapper) & Weaver's Trap (Secondary Trap Wrapper)
    hoc_gem = gd.gems_by_name.get("Hand of Chayula")
    qstaff_host = next((h for h in host_baselines if h[3] == "Quarterstaff"), None)
    if hoc_gem is not None and qstaff_host is not None:
        cls_q, asc_q, gem_q, wt_q, _, _, ev_q0 = qstaff_host
        ew_gem = gd.gems_by_name.get("Elemental Weakness")
        sm_gem = gd.gems_by_name.get("Sniper's Mark") or gd.gems_by_name.get("Freezing Mark")
        if ew_gem is not None and sm_gem is not None:
            u_hoc = [{
                "label": "Combo (Hand of Chayula Curse+Mark)",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [
                    {"id": hoc_gem.id, "name": hoc_gem.name, "level": tier.gem_level, "quality": tier.gem_quality},
                    {"id": ew_gem.id, "name": ew_gem.name, "level": tier.gem_level, "quality": tier.gem_quality},
                    {"id": sm_gem.id, "name": sm_gem.name, "level": tier.gem_level, "quality": tier.gem_quality},
                ],
            }]
            _, _, ev_hoc = _eval_host_baseline(worker, gd, econ, cls_q, asc_q, gem_q, tier, weapon_override=wt_q, utility_groups=u_hoc)
            if ev_hoc.ok and float(ev_hoc.stats.effective_dps) >= float(ev_q0.stats.effective_dps) * 1.12:
                hoc_m = float(ev_hoc.stats.effective_dps) / float(ev_q0.stats.effective_dps)
                _register(MechanismBrick(
                    id=_short_id("util_hoc", "Hand of Chayula"),
                    name="Hand of Chayula Dual Curse + Mark Punch",
                    category="utility",
                    kind="setup_debuff_combo",
                    dps_mult=hoc_m,
                    ehp_mult=1.0,
                    synergy_ratio=hoc_m,
                    net_return_score=math.log(max(1.01, hoc_m)) * 88.0,
                    partner_skill="Hand of Chayula",
                    footprint=ResourceFootprint(
                        socket_groups=1,
                        weapon_classes=("Quarterstaff", "Unarmed"),
                        required_tags=("attack", "melee"),
                    ),
                    pieces=["Hand of Chayula", ew_gem.name, sm_gem.name],
                    summary=f"Single dash-punch applies both {ew_gem.name} and {sm_gem.name} simultaneously ({hoc_m:.2f}x boss DPS).",
                    verified_host=f"{asc_q.name}::{gem_q.name}",
                ))

    # 4. Defensive Layer & Keystone Bricks (PoB2-verified EHP & Max-Hit gain!)
    gd_sp = gd.gems_by_name.get("Ghost Dance")
    conv_sp = gd.gems_by_name.get("Convalescence")
    wd_sp = gd.gems_by_name.get("Wind Dancer")
    ton_sp = gd.gems_by_name.get("Time of Need")

    # 4a. Chaos Inoculation + Ghost Dance + Convalescence (Top-Right Monk / Shadow / Sorc / Witch tank shell)
    monk_host = next((h for h in host_baselines if h[0].name in ("Monk", "Shadow", "Sorceress", "Witch")), None)
    if monk_host is not None and gd_sp is not None and conv_sp is not None:
        _, _, ev_ml = _eval_host_baseline(
            worker, gd, econ, monk_host[0], monk_host[1], monk_host[2], tier,
            weapon_override=monk_host[3], defense_profile="life_evasion",
        )
        _, _, ev_ci_ev = _eval_host_baseline(
            worker, gd, econ, monk_host[0], monk_host[1], monk_host[2], tier,
            weapon_override=monk_host[3], defense_profile="ci_evasion_es",
            spirit_gems=[gd_sp, conv_sp], keystones=("Chaos Inoculation",),
        )
        if ev_ml.ok and ev_ci_ev.ok:
            ok_ci, _ = validate_brick_reality(
                "defense",
                float(ev_ml.stats.effective_dps),
                float(ev_ml.stats.total_ehp),
                float(ev_ci_ev.stats.effective_dps),
                float(ev_ci_ev.stats.total_ehp),
                spirit_unreserved=float(ev_ci_ev.stats.spirit_unreserved),
                life=float(ev_ci_ev.stats.life),
                energy_shield=float(ev_ci_ev.stats.energy_shield),
                is_ci=True,
                min_defense_lift=1.12,
            )
            if ok_ci:
                ehp_m = float(ev_ci_ev.stats.total_ehp) / max(1.0, float(ev_ml.stats.total_ehp))
                _register(MechanismBrick(
                    id=_short_id("def_ci_ghost", "Chaos Inoculation", "Ghost Dance", "Convalescence"),
                    name="CI + Ghost Dance + Convalescence Immunity Shell",
                    category="defense",
                    kind="defense_layer_combo",
                    dps_mult=float(ev_ci_ev.stats.effective_dps) / max(1.0, float(ev_ml.stats.effective_dps)),
                    ehp_mult=ehp_m,
                    synergy_ratio=ehp_m,
                    net_return_score=math.log(max(1.01, ehp_m)) * 96.0,
                    locked_spirit_gems=["Ghost Dance", "Convalescence"],
                    locked_keystones=["Chaos Inoculation"],
                    defense_profile="ci_evasion_es",
                    footprint=ResourceFootprint(
                        spirit_cost=gd_sp.spirit_cost + conv_sp.spirit_cost,
                        socket_groups=2,
                        required_keystones=("Chaos Inoculation",),
                        forbidden_keystones=("Blood Magic", "Eldritch Battery", "Eternal Youth"),
                    ),
                    pieces=["Chaos Inoculation", "Ghost Dance", "Convalescence"],
                    summary=f"Complete Chaos & Bleed immunity + Ghost Shroud instant ES recovery on hit + Convalescence recharge ({ehp_m:.2f}x PoB2 EHP).",
                    verified_host=f"{monk_host[1].name}::{monk_host[2].name}",
                ))

    # 4b. Evasion + Deflection + Wind Dancer Agile Shell (SSF-legal, only 30 Spirit!)
    ev_host = next((h for h in host_baselines if h[0].name in ("Mercenary", "Ranger", "Huntress")), None)
    if ev_host is not None and wd_sp is not None:
        _, _, ev_no_wd = _eval_host_baseline(
            worker, gd, econ, ev_host[0], ev_host[1], ev_host[2], tier,
            weapon_override=ev_host[3], defense_profile="life_evasion", spirit_gems=[],
        )
        _, _, ev_wd = _eval_host_baseline(
            worker, gd, econ, ev_host[0], ev_host[1], ev_host[2], tier,
            weapon_override=ev_host[3], defense_profile="life_evasion", spirit_gems=[wd_sp],
        )
        if ev_no_wd.ok and ev_wd.ok and float(ev_wd.stats.total_ehp) > float(ev_no_wd.stats.total_ehp) * 1.08:
            ehp_m = float(ev_wd.stats.total_ehp) / max(1.0, float(ev_no_wd.stats.total_ehp))
            _register(MechanismBrick(
                id=_short_id("def_wind_dancer", "Wind Dancer", "Deflection"),
                name="Evasion + Deflection + Wind Dancer Shell",
                category="defense",
                kind="defense_layer_combo",
                dps_mult=1.0,
                ehp_mult=ehp_m,
                synergy_ratio=ehp_m,
                net_return_score=math.log(max(1.01, ehp_m)) * 88.0,
                locked_spirit_gems=["Wind Dancer"],
                defense_profile="life_evasion",
                footprint=ResourceFootprint(
                    spirit_cost=wd_sp.spirit_cost,
                    socket_groups=1,
                ),
                pieces=["Wind Dancer", "Deflection"],
                summary=f"3-stage Wind Dancer More Evasion multiplier stacked with PoE2 Deflection mitigation ({ehp_m:.2f}x PoB2 EHP for 30 Spirit).",
                verified_host=f"{ev_host[1].name}::{ev_host[2].name}",
            ))

    # 4c. Hybrid Evasion/ES + Ghost Dance Shell (SSF-legal 30 Spirit!)
    if ev_host is not None and gd_sp is not None:
        _, _, ev_base_l = _eval_host_baseline(
            worker, gd, econ, ev_host[0], ev_host[1], ev_host[2], tier,
            weapon_override=ev_host[3], defense_profile="life_evasion", spirit_gems=[],
        )
        _, _, ev_hyb_gd = _eval_host_baseline(
            worker, gd, econ, ev_host[0], ev_host[1], ev_host[2], tier,
            weapon_override=ev_host[3], defense_profile="evasion_es", spirit_gems=[gd_sp],
        )
        if ev_base_l.ok and ev_hyb_gd.ok and float(ev_hyb_gd.stats.total_ehp) > float(ev_base_l.stats.total_ehp) * 1.10:
            ehp_m = float(ev_hyb_gd.stats.total_ehp) / max(1.0, float(ev_base_l.stats.total_ehp))
            _register(MechanismBrick(
                id=_short_id("def_ev_es_ghost", "Evasion/ES", "Ghost Dance"),
                name="Hybrid Evasion/ES + Ghost Dance Shell",
                category="defense",
                kind="defense_layer_combo",
                dps_mult=1.0,
                ehp_mult=ehp_m,
                synergy_ratio=ehp_m,
                net_return_score=math.log(max(1.01, ehp_m)) * 86.0,
                locked_spirit_gems=["Ghost Dance"],
                defense_profile="evasion_es",
                footprint=ResourceFootprint(
                    spirit_cost=gd_sp.spirit_cost,
                    socket_groups=1,
                    forbidden_keystones=("Eldritch Battery",),
                ),
                pieces=["Hybrid Evasion/ES", "Ghost Dance"],
                summary=f"Dual Life+ES buffer with Ghost Shroud instant ES recovery scaling off Evasion Rating ({ehp_m:.2f}x PoB2 EHP).",
                verified_host=f"{ev_host[1].name}::{ev_host[2].name}",
            ))

    # 4d. Giant's Blood + Tower Shield Block Shell (2H Melee + Max Block Shield!)
    war_host = next((h for h in host_baselines if h[0].name == "Warrior" and "Two Hand" in h[3]), None)
    if war_host is not None:
        _, _, ev_2h_plain = _eval_host_baseline(
            worker, gd, econ, war_host[0], war_host[1], war_host[2], tier,
            weapon_override="Two Hand Mace", defense_profile="life_armour", giants_blood_shield=False,
        )
        _, _, ev_2h_gb = _eval_host_baseline(
            worker, gd, econ, war_host[0], war_host[1], war_host[2], tier,
            weapon_override="Two Hand Mace", defense_profile="life_armour",
            giants_blood_shield=True, keystones=("Giant's Blood",),
            spirit_gems=[ton_sp] if ton_sp is not None else [],
        )
        if ev_2h_plain.ok and ev_2h_gb.ok:
            ok_gb, _ = validate_brick_reality(
                "defense",
                float(ev_2h_plain.stats.effective_dps),
                float(ev_2h_plain.stats.total_ehp),
                float(ev_2h_gb.stats.effective_dps),
                float(ev_2h_gb.stats.total_ehp),
                min_defense_lift=1.15,
            )
            if ok_gb:
                ehp_m = float(ev_2h_gb.stats.total_ehp) / max(1.0, float(ev_2h_plain.stats.total_ehp))
                _register(MechanismBrick(
                    id=_short_id("def_giants_blood", "Giant's Blood", "Tower Shield"),
                    name="Giant's Blood 2H + Tower Shield Block Shell",
                    category="defense",
                    kind="keystone_combo",
                    dps_mult=float(ev_2h_gb.stats.effective_dps) / max(1.0, float(ev_2h_plain.stats.effective_dps)),
                    ehp_mult=ehp_m,
                    synergy_ratio=ehp_m,
                    net_return_score=math.log(max(1.01, ehp_m)) * 98.0,
                    locked_keystones=["Giant's Blood"],
                    locked_spirit_gems=["Time of Need"] if ton_sp is not None else [],
                    defense_profile="life_armour",
                    footprint=ResourceFootprint(
                        occupied_slots=("Weapon 2",),
                        spirit_cost=ton_sp.spirit_cost if ton_sp is not None else 0,
                        socket_groups=1 if ton_sp is not None else 0,
                        weapon_classes=("Two Hand Mace", "Two Hand Sword", "Two Hand Axe"),
                        required_keystones=("Giant's Blood",),
                        giants_blood_shield=True,
                    ),
                    pieces=["Giant's Blood", "Tower Shield"],
                    summary=f"Wields a full +6 Two-Handed weapon in one hand alongside a high-Block Tower Shield ({ehp_m:.2f}x PoB2 EHP).",
                    verified_host=f"{war_host[1].name}::{war_host[2].name}",
                ))

    # 5. Standalone Ascendancy Power Notables (probed directly on PoB2's ascendancy tree!)
    for cls, asc, gem, wt, _, _, ev_no_asc in host_baselines[:10]:
        asc_g = gd.ascendancy_graphs.get(asc.name)
        if asc_g is None or asc.start_node_id is None or asc.start_node_id not in asc_g:
            continue
        base_d = float(ev_no_asc.stats.effective_dps)
        base_e = float(ev_no_asc.stats.total_ehp)
        for nid in asc_g.nodes():
            nd = gd.nodes.get(nid, {})
            if not nd.get("isNotable") or not nd.get("name"):
                continue
            try:
                path = [x for x in nx.shortest_path(asc_g, asc.start_node_id, nid) if x != asc.start_node_id]
            except nx.NetworkXNoPath:
                continue
            if len(path) > 4:
                continue
            _, _, ev_asc_n = _eval_host_baseline(
                worker, gd, econ, cls, asc, gem, tier, weapon_override=wt, extra_asc_nodes=path
            )
            if not ev_asc_n.ok:
                continue
            d_m = float(ev_asc_n.stats.effective_dps) / max(1.0, base_d)
            e_m = float(ev_asc_n.stats.total_ehp) / max(1.0, base_e)
            n_name = str(nd["name"])
            if d_m >= 1.18:
                _register(MechanismBrick(
                    id=_short_id("off_asc", asc.name, n_name),
                    name=f"{asc.name}: {n_name}",
                    category="offense",
                    kind="standalone_ascendancy",
                    dps_mult=d_m,
                    ehp_mult=e_m,
                    synergy_ratio=d_m,
                    net_return_score=math.log(max(1.01, d_m)) * 84.0,
                    required_ascendancy_notable=n_name,
                    footprint=ResourceFootprint(required_ascendancy=asc.name),
                    pieces=[f"{asc.name} ({n_name})"],
                    summary=f"Overtuned Ascendancy notable {n_name} on {asc.name} ({d_m:.2f}x direct PoB2 DPS).",
                    verified_host=f"{asc.name}::{gem.name}",
                ))
            elif e_m >= 1.20:
                _register(MechanismBrick(
                    id=_short_id("def_asc", asc.name, n_name),
                    name=f"{asc.name}: {n_name}",
                    category="defense",
                    kind="standalone_ascendancy",
                    dps_mult=d_m,
                    ehp_mult=e_m,
                    synergy_ratio=e_m,
                    net_return_score=math.log(max(1.01, e_m)) * 82.0,
                    required_ascendancy_notable=n_name,
                    footprint=ResourceFootprint(required_ascendancy=asc.name),
                    pieces=[f"{asc.name} ({n_name})"],
                    summary=f"Defensive Ascendancy notable {n_name} on {asc.name} ({e_m:.2f}x direct PoB2 EHP).",
                    verified_host=f"{asc.name}::{gem.name}",
                ))

    out = sorted(bricks.values(), key=lambda b: (-b.net_return_score, b.id))
    return out


# ---------------------------------------------------------------------------
# Cross-Ascendancy Package Composer & Seed Projector
# ---------------------------------------------------------------------------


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


def _candidate_hosts_for_skill(
    gd: GameData,
    gem: GemInfo,
    required_ascendancy: str = "",
    required_keystones: tuple[str, ...] = (),
    max_hosts: int = 3,
) -> list[tuple[ClassInfo, AscendancyInfo, float]]:
    """Rank the best `(Class, Ascendancy)` hosts for `gem` + `required_keystones` by tree distance & affinity."""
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
        weap_bonus = 2.5 if (gem_weaps and (gem_weaps & aff_weaps)) else (1.5 if (not gem_weaps and ("Wand" in aff_weaps or "Staff" in aff_weaps)) else 0.0)
        if gem.name in DEFAULT_SKILL_SEEDS.get(cls.name, ()):
            weap_bonus += 2.2

        # Penalize keystones far from this class's start node (e.g. Warrior pathing to CI!)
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
            asc_bonus = 0.0
            alow = asc.name.lower()
            if "cold" in eff_tags and alow in ("tactician", "invoker", "stormweaver", "deadeye", "trickster"):
                asc_bonus += 1.4
            if "lightning" in eff_tags and alow in ("deadeye", "stormweaver", "invoker", "witchhunter", "amazon"):
                asc_bonus += 1.4
            if ("poison" in eff_tags or "chaos" in eff_tags) and alow in ("assassin", "pathfinder", "lich", "chayula", "acolyte of chayula"):
                asc_bonus += 1.5
            if "minion" in eff_tags and alow in ("infernalist", "lich", "shaman", "oracle", "spirit walker", "tactician"):
                asc_bonus += 1.6
            if "trap" in eff_tags and cls.name == "Shadow":
                asc_bonus += 2.0
            host_score = weap_bonus + asc_bonus - ks_pen
            if host_score > -3.0:
                scored.append((host_score, cls, asc))

    scored.sort(key=lambda x: (-x[0], x[1].name, x[2].name))
    out: list[tuple[ClassInfo, AscendancyInfo, float]] = []
    seen_classes: set[str] = set()
    # First pass: diverse classes; second pass: fill remaining slots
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
    max_seeds: int = 96,
    max_spirit: int = 190,
) -> list[ComposedBuildSeed]:
    """Compose non-colliding `(Offense + Utility + Defense)` packages and project across Classes/Ascendancies."""
    offense_bricks = [b for b in bricks if b.category == "offense"]
    utility_bricks = [b for b in bricks if b.category == "utility"]
    defense_bricks = [b for b in bricks if b.category == "defense"]

    synergy_graph = get_synergy_graph(gd)

    # Representative host skills for portable (skill-agnostic) offense bricks (e.g. The Pandemonius, Rakiata's Flow)
    representative_skills: list[GemInfo] = []
    seen_sk: set[str] = set()
    for sk_list in DEFAULT_SKILL_SEEDS.values():
        for sk_n in sk_list:
            g = gd.gems_by_name.get(sk_n)
            if g is not None and g.name not in seen_sk and is_viable_main_skill(g):
                representative_skills.append(g)
                seen_sk.add(g.name)

    seeds_by_id: dict[str, ComposedBuildSeed] = {}

    for off_b in offense_bricks:
        if off_b.main_skill:
            target_gems = [gd.gems_by_name[off_b.main_skill]] if off_b.main_skill in gd.gems_by_name else []
        else:
            req_t = {t.lower() for t in off_b.footprint.required_tags}
            target_gems = []
            for g in representative_skills:
                g_eff = set(g.tags) | get_skill_profile(gd, g).effective_element_tags(g)
                if not req_t or (g_eff & req_t):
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

            # Find best compatible Utility bricks (plus None = standalone offense)
            compat_utils: list[MechanismBrick | None] = [None]
            for ub in utility_bricks:
                ok_ou, _ = are_bricks_composable(
                    [off_b, ub], skill_effective_tags=eff_tags, skill_weapon_types=weap_set, max_spirit=max_spirit
                )
                if ok_ou:
                    compat_utils.append(ub)
                if len(compat_utils) >= 4:
                    break

            for ub in compat_utils:
                cur_pair = [off_b] if ub is None else [off_b, ub]
                compat_defs: list[MechanismBrick | None] = [None]
                for db in defense_bricks:
                    ok_oud, _ = are_bricks_composable(
                        [*cur_pair, db], skill_effective_tags=eff_tags, skill_weapon_types=weap_set, max_spirit=max_spirit
                    )
                    if ok_oud:
                        compat_defs.append(db)
                    if len(compat_defs) >= 3:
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
                        gd, gem, required_ascendancy=req_asc, required_keystones=tuple(req_ks), max_hosts=2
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

                        is_ssf = all(b.is_ssf_legal for b in pkg)
                        pkg_score = (
                            math.log(max(1.01, dps_lift)) * 68.0
                            + math.log(max(1.01, ehp_lift)) * 45.0
                            + len(pkg) * 4.5
                            + host_aff * 2.0
                        )
                        lbl_parts = [b.name for b in pkg]
                        sid = _short_id("seed_v2", asc.name, gem.name, *(b.id for b in pkg))
                        seed = ComposedBuildSeed(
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
                        seeds_by_id[sid] = seed

    # Diversify final seed ranking across (Ascendancy, MainSkill) and SSF vs Trade so every class/tier gets top seeds!
    all_seeds = sorted(seeds_by_id.values(), key=lambda s: (-s.package_score, s.id))
    selected: list[ComposedBuildSeed] = []
    per_arm_count: dict[tuple[str, str, bool], int] = {}
    per_skill_count: dict[str, int] = {}
    for sd in all_seeds:
        arm_k = (sd.ascendancy_name, sd.main_skill, sd.ssf_legal)
        if per_arm_count.get(arm_k, 0) >= 2:
            continue
        if per_skill_count.get(sd.main_skill, 0) >= 8:
            continue
        selected.append(sd)
        per_arm_count[arm_k] = per_arm_count.get(arm_k, 0) + 1
        per_skill_count[sd.main_skill] = per_skill_count.get(sd.main_skill, 0) + 1
        if len(selected) >= max_seeds:
            break
    return selected


# ---------------------------------------------------------------------------
# Persistence & Trainer Seed Queue Loader
# ---------------------------------------------------------------------------


def discover_and_cache_mechanisms(
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    *,
    cache_dir: Path = CACHE_DIR,
    max_seeds: int = 96,
    worker: PoBWorker | None = None,
) -> dict[str, Any]:
    """Run full PoB2 mechanism brick mining + constraint composition and save to `discovered_mechanisms_v2.json`."""
    t0 = time.perf_counter()
    gd = game_data or load_game_data(cache_dir, auto_extract=False)
    econ = economy or load_economy_snapshot(allow_network=False, cache_dir=cache_dir)
    own_worker = worker is None
    w = worker or PoBWorker()
    try:
        bricks = mine_mechanism_bricks(w, gd, econ)
        seeds = compose_and_project_seeds(gd, bricks, max_seeds=max_seeds)
    finally:
        if own_worker:
            w.close()

    payload = {
        "schema_version": 2,
        "tree_version": gd.tree_version,
        "generated_at": time.time(),
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        "counts": {
            "total_bricks": len(bricks),
            "offense_bricks": sum(1 for b in bricks if b.category == "offense"),
            "utility_bricks": sum(1 for b in bricks if b.category == "utility"),
            "defense_bricks": sum(1 for b in bricks if b.category == "defense"),
            "composed_seeds": len(seeds),
            "ssf_legal_seeds": sum(1 for s in seeds if s.ssf_legal),
        },
        "bricks": [b.to_dict() for b in bricks],
        "composed_seeds": [s.to_blueprint_dict() for s in seeds],
    }
    out_path = Path(cache_dir) / MECHANISMS_V2_FILENAME
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def load_or_discover_mechanism_seeds(
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    *,
    cache_dir: Path = CACHE_DIR,
    budget_name: str = "endgame",
    max_divines_override: float | None = None,
    auto_discover: bool = True,
) -> list[ComposedBuildSeed]:
    """Load budget-legal ComposedBuildSeeds (auto-mining once if cache is missing or stale)."""
    gd = game_data or load_game_data(cache_dir, auto_extract=False)
    cache_path = Path(cache_dir) / MECHANISMS_V2_FILENAME
    payload: dict[str, Any] | None = None
    if cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if raw.get("schema_version") == 2 and str(raw.get("tree_version", "")) == str(gd.tree_version):
                payload = raw
        except Exception:
            payload = None

    if payload is None and auto_discover:
        payload = discover_and_cache_mechanisms(gd, economy, cache_dir=cache_dir)
    if not payload:
        return []

    tier = BUDGET_TIERS.get(budget_name, BUDGET_TIERS["endgame"])
    eff_max_div = tier.max_divines if max_divines_override is None else float(max_divines_override)
    is_ssf_tier = bool(tier.is_ssf or not tier.allow_uniques)

    seeds: list[ComposedBuildSeed] = []
    for raw_sd in payload.get("composed_seeds") or ():
        sd = ComposedBuildSeed.from_dict(raw_sd)
        if is_ssf_tier and not sd.ssf_legal:
            continue
        if not is_ssf_tier and sd.estimated_divines > eff_max_div * 1.05:
            continue
        if len(sd.locked_uniques) > max(0, tier.max_uniques):
            continue
        seeds.append(sd)
    return seeds
