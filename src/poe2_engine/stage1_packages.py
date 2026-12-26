"""Atomic multi-piece Stage-1 build packages (Component 2B).

Generates coherent, budget-checked, strictly registry-gated multi-piece Stage-1
packages purely from PoE2 1.0 extracted game data (`game.sqlite`, `gems.json`,
`uniques.json`, `tree.json`, `SynergyGraph`, and `verified_interactions.json`)
with zero hardcoded build names or archetype recipes.

Consumes `game_combo_edges.py` directly when present and falls back cleanly to
direct `game_data` + `sqlite3` extraction implementing the exact same
`MechanicEdge` schema so standalone callers and tests remain decoupled.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
import inspect
import json
from pathlib import Path
import re
try:
    import sqlite3
except ImportError:  # pragma: no cover - Pyodide / WASM has no sqlite3
    sqlite3 = None  # type: ignore[assignment]
from typing import Any, Literal, Sequence

import networkx as nx

from . import charge_cycle, charge_discovery, energy_trigger, gas_rotation, granted_synergies, oil_rotation
from .config import BUDGET_TIERS, BudgetTier
from .data_extractor import (
    AscendancyInfo,
    ClassInfo,
    GameData,
    GemInfo,
    _GRANTS_SKILL_RE,
    support_family_keys,
)
from .economy import EconomySnapshot, is_lineage_allowed_for_tier
from .gear import _defense_profile_for_gem, _weapon_type_for_skill, eligible_offense_profiles
from .mechanic_primitives import (
    InteractionRegistry,
    VerifiedInteraction,
    classify_interaction_tier,
    default_game_sqlite_path,
    load_verified_interactions,
)
from .skill_profiles import get_skill_profile
from .synergy import (
    compute_skill_ascendancy_affinity,
    extract_ascendancy_granted_skills,
    get_synergy_graph,
    required_ascendancy_node_for_skill,
)
from .uniques import _active_unique_text

Stage1PackageFamily = Literal[
    "driver_energy_meta",
    "conversion_ailment_chain",
    "ailment_dot_core",
    "skill_granting_core",
    "frenzy_refill_core",
    "companion_codps_core",
]

STAGE1_FAMILIES: tuple[Stage1PackageFamily, ...] = (
    "driver_energy_meta",
    "conversion_ailment_chain",
    "ailment_dot_core",
    "skill_granting_core",
    "frenzy_refill_core",
    "companion_codps_core",
)


# ---------------------------------------------------------------------------
# Public Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MechanicEdge:
    """Fallback `MechanicEdge` matching `game_combo_edges.MechanicEdge`."""

    kind: str
    source_kind: str
    source_name: str
    bridge_name: str
    target_kind: str
    target_name: str
    stat_ids: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    rule_ids: tuple[str, ...] = ()
    tier: int = 1


@dataclass(frozen=True)
class Stage1Package:
    """Atomic multi-piece Stage-1 build seed compatible with `trainer.py`."""

    id: str
    family: Stage1PackageFamily
    label: str
    ascendancy_name: str
    main_skill: str
    weapon_family: str = ""
    dual_wield: bool = False
    offense_profile: str = ""
    defense_profile: str = ""
    locked_uniques: tuple[str, ...] = ()
    locked_keystones: tuple[str, ...] = ()
    required_ascendancy_notable: str = ""
    locked_supports: tuple[str, ...] = ()
    locked_spirit_gems: tuple[str, ...] = ()
    trigger_payload: str = ""
    trigger_supports: tuple[str, ...] = ()
    partner_skill: str = ""
    locked_partner_supports: tuple[str, ...] = ()
    rule_ids: tuple[str, ...] = ()
    tier: int = 1  # 1 = verified/official, 2 = experimental-only

    def to_blueprint_dict(self) -> dict[str, Any]:
        """Serialize to a dict 100% compatible with `trainer.py`'s `combined_raw_bps`."""
        pieces: list[str] = [self.main_skill]
        for token in (
            self.required_ascendancy_notable,
            *self.locked_uniques,
            *self.locked_keystones,
            *self.locked_spirit_gems,
            self.trigger_payload,
            self.partner_skill,
            *self.locked_supports[:2],
        ):
            if token and token not in pieces:
                pieces.append(token)
        return {
            "id": self.id,
            "label": self.label,
            "ascendancy_name": self.ascendancy_name,
            "main_skill": self.main_skill,
            "weapon_family": self.weapon_family,
            "dual_wield": bool(self.dual_wield),
            "offense_profile": self.offense_profile,
            "defense_profile": self.defense_profile,
            "locked_uniques": list(self.locked_uniques),
            "locked_keystones": list(self.locked_keystones),
            "required_ascendancy_notable": self.required_ascendancy_notable,
            "locked_supports": list(self.locked_supports),
            "locked_spirit_gems": list(self.locked_spirit_gems),
            "trigger_payload": self.trigger_payload,
            "trigger_supports": list(self.trigger_supports),
            "partner_skill": self.partner_skill,
            "locked_partner_supports": list(self.locked_partner_supports),
            "empty_offhand": False,
            "giants_blood_shield": False,
            "stat_axis": "",
            "rule_ids": list(self.rule_ids),
            "package_rule_ids": list(self.rule_ids),
            "rule_tier": int(self.tier),
            "stage1_package_family": self.family,
            "pieces": pieces,
            "summary": f"[{self.family}] {self.label}",
        }


def _make_package_id(
    family: str,
    ascendancy_name: str,
    main_skill: str,
    weapon_family: str,
    dual_wield: bool,
    offense_profile: str,
    locked_uniques: tuple[str, ...],
    locked_keystones: tuple[str, ...],
    required_ascendancy_notable: str,
    locked_spirit_gems: tuple[str, ...],
    trigger_payload: str,
    partner_skill: str,
    locked_supports: tuple[str, ...],
) -> str:
    payload = {
        "family": family,
        "asc": ascendancy_name,
        "main": main_skill,
        "weap": weapon_family,
        "dw": bool(dual_wield),
        "off": offense_profile,
        "uniques": list(locked_uniques),
        "ks": list(locked_keystones),
        "notable": required_ascendancy_notable,
        "spirit": list(locked_spirit_gems),
        "payload": trigger_payload,
        "partner": partner_skill,
        "sups": list(locked_supports),
    }
    digest = sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:20]
    return f"s1pkg_{digest}"


def _build_package(
    *,
    family: Stage1PackageFamily,
    label: str,
    ascendancy_name: str,
    main_skill: str,
    weapon_family: str = "",
    dual_wield: bool = False,
    offense_profile: str = "",
    defense_profile: str = "",
    locked_uniques: Sequence[str] = (),
    locked_keystones: Sequence[str] = (),
    required_ascendancy_notable: str = "",
    locked_supports: Sequence[str] = (),
    locked_spirit_gems: Sequence[str] = (),
    trigger_payload: str = "",
    trigger_supports: Sequence[str] = (),
    partner_skill: str = "",
    locked_partner_supports: Sequence[str] = (),
    rule_ids: Sequence[str] = (),
    tier: int = 1,
) -> Stage1Package:
    lu = tuple(dict.fromkeys(str(x).strip() for x in locked_uniques if str(x).strip()))
    lk = tuple(dict.fromkeys(str(x).strip() for x in locked_keystones if str(x).strip()))
    ls = tuple(dict.fromkeys(str(x).strip() for x in locked_supports if str(x).strip()))
    lsp = tuple(dict.fromkeys(str(x).strip() for x in locked_spirit_gems if str(x).strip()))
    ts = tuple(dict.fromkeys(str(x).strip() for x in trigger_supports if str(x).strip()))
    lps = tuple(dict.fromkeys(str(x).strip() for x in locked_partner_supports if str(x).strip()))
    rids = tuple(dict.fromkeys(str(x).strip() for x in rule_ids if str(x).strip()))
    pid = _make_package_id(
        family=family,
        ascendancy_name=ascendancy_name,
        main_skill=main_skill,
        weapon_family=weapon_family,
        dual_wield=dual_wield,
        offense_profile=offense_profile,
        locked_uniques=lu,
        locked_keystones=lk,
        required_ascendancy_notable=required_ascendancy_notable,
        locked_spirit_gems=lsp,
        trigger_payload=trigger_payload,
        partner_skill=partner_skill,
        locked_supports=ls,
    )
    return Stage1Package(
        id=pid,
        family=family,
        label=label,
        ascendancy_name=ascendancy_name,
        main_skill=main_skill,
        weapon_family=weapon_family,
        dual_wield=bool(dual_wield),
        offense_profile=offense_profile,
        defense_profile=defense_profile,
        locked_uniques=lu,
        locked_keystones=lk,
        required_ascendancy_notable=required_ascendancy_notable,
        locked_supports=ls,
        locked_spirit_gems=lsp,
        trigger_payload=trigger_payload,
        trigger_supports=ts,
        partner_skill=partner_skill,
        locked_partner_supports=lps,
        rule_ids=rids,
        tier=int(tier),
    )


# ---------------------------------------------------------------------------
# Strict Registry & Budget Gates
# ---------------------------------------------------------------------------


def resolve_rules_tier(
    rule_ids: Sequence[str],
    registry: InteractionRegistry | None = None,
) -> int:
    """Resolve effective confidence tier for a package's governing `rule_ids`.

    - Empty `rule_ids` -> `1` (native PoB2 mechanics, no special override).
    - ANY `disproved` rule (tier 3) -> `3` (ALWAYS blocked).
    - ANY `unverified_hypothesis` or unknown/unregistered rule (tier 2) -> `2`
      (experimental-only, NEVER emitted when `experimental_search=False`).
    - ALL rules `verified` (tier 1) -> `1`.
    """
    if not rule_ids:
        return 1
    reg = registry if registry is not None else load_verified_interactions()
    effective = 1
    for rid in rule_ids:
        rule = reg.get(rid)
        if rule is None:
            effective = max(effective, 2)
        elif rule.is_disproved or rule.tier == 3:
            return 3
        elif not rule.is_verified or rule.tier == 2:
            effective = max(effective, 2)
    return effective


def _package_cost_divines(
    pkg: Stage1Package,
    game_data: GameData,
    economy: EconomySnapshot,
) -> tuple[bool, float]:
    """Return `(budget_structurally_legal, estimated_divines)` for uniques + lineage supports."""
    total = 0.0
    for uname in pkg.locked_uniques:
        if uname not in game_data.uniques_by_name:
            return False, float("inf")
        price = float(economy.price_of_unique(uname, default_divines=3.0))
        if price <= 0.0:
            price = 0.05
        # Frenzy refill equips a dual-wield swap pair of the same unique sword.
        mult = 2 if (pkg.family == "frenzy_refill_core" and len(pkg.locked_uniques) == 1) else 1
        total += price * mult

    seen_lineage: set[str] = set()
    for sup_name in (*pkg.locked_supports, *pkg.trigger_supports, *pkg.locked_partner_supports):
        sup = game_data.support_gems_by_name.get(sup_name)
        if sup is None:
            return False, float("inf")
        if sup.is_lineage and sup.name not in seen_lineage:
            seen_lineage.add(sup.name)
            total += float(economy.price_of_lineage_support(sup.name, default_divines=5.0))
    return True, total


def _passes_gates(
    pkg: Stage1Package,
    game_data: GameData,
    economy: EconomySnapshot,
    tier_cfg: BudgetTier,
    registry: InteractionRegistry,
    *,
    one_button: bool,
    experimental_search: bool,
) -> Stage1Package | None:
    """Enforce registry tier, one-button, SSF, lineage, and Divine budget gates."""
    eff_tier = max(int(pkg.tier), resolve_rules_tier(pkg.rule_ids, registry))
    if eff_tier >= 3:
        return None
    if eff_tier == 2 and not experimental_search:
        return None

    if one_button and (pkg.partner_skill or pkg.locked_partner_supports):
        return None
    if pkg.locked_partner_supports and not pkg.partner_skill:
        return None

    if pkg.locked_uniques:
        needed_u = 2 if (pkg.family == "frenzy_refill_core" and len(pkg.locked_uniques) == 1) else len(pkg.locked_uniques)
        if tier_cfg.is_ssf or not tier_cfg.allow_uniques or tier_cfg.max_uniques < needed_u:
            return None

    lineage_ok = (not tier_cfg.is_ssf) and is_lineage_allowed_for_tier(tier_cfg.name, tier_cfg.character_level)
    for sup_name in (*pkg.locked_supports, *pkg.trigger_supports, *pkg.locked_partner_supports):
        sup = game_data.support_gems_by_name.get(sup_name)
        if sup is None or sup.unlock_level > tier_cfg.character_level:
            return None
        if sup.is_lineage and not lineage_ok:
            return None

    struct_ok, cost = _package_cost_divines(pkg, game_data, economy)
    if not struct_ok or cost > float(tier_cfg.max_divines) + 1e-9:
        return None

    if eff_tier != pkg.tier:
        pkg = Stage1Package(
            id=pkg.id,
            family=pkg.family,
            label=pkg.label,
            ascendancy_name=pkg.ascendancy_name,
            main_skill=pkg.main_skill,
            weapon_family=pkg.weapon_family,
            dual_wield=pkg.dual_wield,
            offense_profile=pkg.offense_profile,
            defense_profile=pkg.defense_profile,
            locked_uniques=pkg.locked_uniques,
            locked_keystones=pkg.locked_keystones,
            required_ascendancy_notable=pkg.required_ascendancy_notable,
            locked_supports=pkg.locked_supports,
            locked_spirit_gems=pkg.locked_spirit_gems,
            trigger_payload=pkg.trigger_payload,
            trigger_supports=pkg.trigger_supports,
            partner_skill=pkg.partner_skill,
            locked_partner_supports=pkg.locked_partner_supports,
            rule_ids=pkg.rule_ids,
            tier=eff_tier,
        )
    return pkg


# ---------------------------------------------------------------------------
# Lazy `game_combo_edges` Adapter + Direct SQLite / `game_data` Fallback
# ---------------------------------------------------------------------------


_EDGE_CACHE: dict[tuple[int, str, int, str], Any] = {}


def _resolve_db_path(db_path: str | Path | None) -> Path | None:
    if db_path is not None:
        p = Path(db_path)
        return p if p.is_file() else None
    found = default_game_sqlite_path()
    if found is not None and found.is_file():
        return found
    repo_root = Path(__file__).resolve().parents[2]
    for parent in (repo_root, *repo_root.parents[:3]):
        idx_dir = parent / "build" / "game-index"
        if idx_dir.is_dir():
            for cand in (idx_dir / "game.sqlite", *sorted(idx_dir.glob("game-*.sqlite"), reverse=True)):
                if cand.is_file():
                    return cand
    return None


def _try_import_game_combo_edges() -> Any | None:
    try:
        from . import game_combo_edges
        return game_combo_edges
    except Exception:
        return None


def _call_gce(fn: Any, game_data: GameData, db_path: Path | None, registry: InteractionRegistry) -> Any:
    """Invoke a `game_combo_edges` extractor matching its declared signature."""
    sig = inspect.signature(fn)
    params = sig.parameters
    kwargs: dict[str, Any] = {}
    if "db_path" in params and db_path is not None:
        kwargs["db_path"] = db_path
    if "registry" in params:
        kwargs["registry"] = registry
    if "game_data" in params:
        kwargs["game_data"] = game_data
        return fn(**kwargs)
    return fn(game_data, **kwargs)


def _match_registry_rules_by_names(
    registry: InteractionRegistry,
    source_name: str,
    target_name: str = "",
    *,
    source_kind: str = "",
) -> list[VerifiedInteraction]:
    """Match a pair of mechanic names against `verified_interactions.json` endpoints."""
    src_l = (source_name or "").strip().lower()
    tgt_l = (target_name or "").strip().lower()
    exact_matches: list[tuple[int, VerifiedInteraction]] = []
    for rule in registry.interactions:
        p_tokens = {t.lower() for t in rule.producer.tokens}
        c_tokens = {t.lower() for t in rule.consumer.tokens}
        p_raw = rule.producer.name.lower()

        p_exact = bool(src_l and (src_l in p_tokens or (source_kind == "support" and rule.producer.kind == "support" and src_l == p_raw)))
        c_exact = bool(tgt_l and tgt_l in c_tokens)
        p_alt = bool(tgt_l and tgt_l in p_tokens)
        c_alt = bool(src_l and src_l in c_tokens)

        if p_exact and c_exact:
            exact_matches.append((4, rule))
        elif p_exact and (not tgt_l or rule.consumer.kind in ("state", "stat", "tag", "archetype", "resource")):
            exact_matches.append((3, rule))
        elif p_alt and (not src_l or c_alt or rule.consumer.kind in ("state", "stat", "tag", "archetype", "resource")):
            exact_matches.append((2, rule))
        elif c_exact and rule.producer.kind in ("item", "support", "skill", "passive") and (
            not src_l or src_l in p_raw or p_raw in src_l
        ):
            exact_matches.append((2, rule))
    exact_matches.sort(key=lambda pair: (-pair[0], pair[1].tier, pair[1].id))
    return [r for _, r in exact_matches]


def _fallback_extract_energy_meta_edges(
    game_data: GameData,
    db_path: Path | None,
    registry: InteractionRegistry,
) -> list[MechanicEdge]:
    """Direct SQLite + `game_data` fallback matching `game_combo_edges.extract_energy_meta_edges`."""
    hosts: list[tuple[str, str, tuple[str, ...]]] = []
    payloads: list[tuple[str, int, tuple[str, ...]]] = []

    if sqlite3 is not None and db_path is not None and db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                for row in conn.execute(
                    """
                    SELECT bit.label AS gem_name,
                           json_extract(ge.data,'$.Id') AS effect_id,
                           GROUP_CONCAT(DISTINCT s.name) AS energy_stats
                    FROM records sg
                    JOIN records bit ON bit.source='BaseItemTypes' AND bit.rid = json_extract(sg.data,'$.BaseItemType')
                    JOIN records gme ON gme.source='GemEffects' AND gme.rid = json_extract(sg.data,'$.GemEffects[0]')
                    JOIN records ge ON ge.source='GrantedEffects' AND ge.rid = json_extract(gme.data,'$.GrantedEffect')
                    JOIN records a ON a.source='ActiveSkills' AND a.rid = json_extract(ge.data,'$.ActiveSkill')
                    LEFT JOIN facts f ON f.owner='GrantedEffectStatSets' AND f.owner_id = json_extract(ge.data,'$.StatSet')
                    LEFT JOIN stats s ON s.rid = f.stat AND (s.name LIKE '%energy%' OR s.name LIKE '%cast_on_%')
                    WHERE sg.source='SkillGems'
                      AND bit.label NOT LIKE '[DNT%'
                      AND a.rid IN (SELECT active_skill FROM skill_types WHERE type_id='GeneratesEnergy')
                      AND a.rid IN (SELECT active_skill FROM skill_types WHERE type_id='TriggersOtherSkill')
                    GROUP BY sg.rid, ge.rid
                    """
                ):
                    gname = str(row[0] or "").strip()
                    if not gname or gname not in game_data.gems_by_name:
                        continue
                    estats = tuple(sorted({t.strip() for t in str(row[2] or "").split(",") if t.strip()}))
                    if "generic_ongoing_trigger_does_not_use_energy" in estats:
                        continue
                    hosts.append((gname, str(row[1] or ""), estats))

                for row in conn.execute(
                    """
                    SELECT bit.label AS gem_name,
                           CAST(json_extract(ge.data,'$.CastTime') AS INTEGER) AS cast_ms,
                           GROUP_CONCAT(DISTINCT st.type_id) AS skill_types
                    FROM records sg
                    JOIN records bit ON bit.source='BaseItemTypes' AND bit.rid = json_extract(sg.data,'$.BaseItemType')
                    JOIN records gme ON gme.source='GemEffects' AND gme.rid = json_extract(sg.data,'$.GemEffects[0]')
                    JOIN records ge ON ge.source='GrantedEffects' AND ge.rid = json_extract(gme.data,'$.GrantedEffect')
                    JOIN records a ON a.source='ActiveSkills' AND a.rid = json_extract(ge.data,'$.ActiveSkill')
                    JOIN skill_types st ON st.active_skill = a.rid
                    WHERE sg.source='SkillGems'
                      AND bit.label NOT LIKE '[DNT%'
                      AND bit.label NOT LIKE 'Playtest%'
                      AND json_extract(ge.data,'$.IsSupport') = 0
                      AND json_extract(ge.data,'$.CastTime') >= 900
                      AND a.rid IN (SELECT active_skill FROM skill_types WHERE type_id='Triggerable')
                      AND a.rid IN (SELECT active_skill FROM skill_types WHERE type_id='Spell')
                      AND a.rid NOT IN (
                          SELECT active_skill FROM skill_types
                          WHERE type_id IN (
                              'Channel','Meta','Minion','Totem','Trap','Curse','Mark',
                              'Aura','Buff','Warcry','HasReservation','Cooldown','InbuiltTrigger'
                          )
                      )
                    GROUP BY sg.rid, ge.rid
                    ORDER BY cast_ms DESC, gem_name ASC
                    """
                ):
                    pname = str(row[0] or "").strip()
                    pgem = game_data.gems_by_name.get(pname)
                    if pgem is None or not energy_trigger.is_payload(game_data, pgem):
                        continue
                    stypes = tuple(sorted({t.strip() for t in str(row[2] or "").split(",") if t.strip()}))
                    payloads.append((pname, int(row[1] or 0), stypes))
            finally:
                conn.close()
        except Exception:
            hosts = []
            payloads = []

    if not hosts:
        for gem in game_data.active_gems:
            if game_data.gem_has_skill_type(gem, "GeneratesEnergy") and game_data.gem_has_skill_type(gem, "TriggersOtherSkill"):
                hosts.append((gem.name, gem.id, ()))

    if not payloads:
        for gem in game_data.active_gems:
            ct_ms = int(round(float(gem.cast_time or 0.0) * 1000))
            if ct_ms >= 900 and energy_trigger.is_payload(game_data, gem):
                payloads.append((gem.name, ct_ms, ()))
        payloads.sort(key=lambda r: (-r[1], r[0]))

    # Pick fast elemental/crit spell drivers from game_data (matching W1's edge shape: driver -> host -> payload)
    drivers = sorted(
        (
            g for g in game_data.active_gems
            if not g.is_support and not g.from_item and g.spirit_cost == 0 and g.tier > 0
            and energy_trigger.can_drive(g)
            and ("spell" in set(g.tags) or "attack" in set(g.tags))
            and not (set(g.tags) & {"curse", "mark", "buff", "aura", "warcry", "minion"})
            and float(g.cast_time or 0.75) <= 0.95
            and bool(set(g.tags) & {"lightning", "cold", "fire"})
        ),
        key=lambda g: ("spell" not in set(g.tags), float(g.cast_time or 1.0), g.name),
    )[:10]

    supported_hosts = set(energy_trigger.HOSTS)
    edges: list[MechanicEdge] = []
    seen_e: set[tuple[str, str, str]] = set()
    for host_name, effect_id, estats in hosts:
        is_pob_host = host_name in supported_hosts
        if is_pob_host:
            rids: tuple[str, ...] = (energy_trigger.RULE,)
            tier = resolve_rules_tier(rids, registry)
        else:
            matched = _match_registry_rules_by_names(registry, host_name)
            rids = (matched[0].id,) if matched else (f"unregistered_energy_meta_host:{host_name}",)
            tier = matched[0].tier if matched else 2
        h_gem = game_data.gems_by_name.get(host_name)
        for drv in drivers[: (8 if is_pob_host else 2)]:
            for payload_name, cast_ms, stypes in payloads[: (6 if is_pob_host else 2)]:
                if payload_name == drv.name or payload_name == host_name:
                    continue
                ekey = (drv.name, host_name, payload_name)
                if ekey in seen_e:
                    continue
                seen_e.add(ekey)
                edges.append(
                    MechanicEdge(
                        kind="ailment_crit_to_energy_meta",
                        source_kind="skill",
                        source_name=drv.name,
                        bridge_name=host_name,
                        target_kind="skill",
                        target_name=payload_name,
                        stat_ids=estats,
                        metadata={
                            "host_effect_id": effect_id,
                            "host_spirit_cost": int(h_gem.spirit_cost) if h_gem else 0,
                            "host_is_pob_supported": is_pob_host,
                            "payload_cast_time_ms": cast_ms,
                            "payload_skill_types": stypes,
                            "payload_is_pob_supported": True,
                            "driver_tags": tuple(sorted(drv.tags)),
                            "driver_cast_time_ms": int(round(float(drv.cast_time or 0.0) * 1000)),
                            "trigger_condition": "crit" if "crit" in host_name.lower() else "elemental_ailment",
                        },
                        rule_ids=rids,
                        tier=tier,
                    )
                )
    return edges


_CONVERT_RE = re.compile(
    r"(\d+)%\s+of\s+(?:(physical|fire|cold|lightning|elemental|chaos)\s+)?damage\s+converted\s+to\s+(fire|cold|lightning|chaos)",
    re.I,
)
_FIRE_SPELLS_CHAOS_RE = re.compile(
    r"fire\s+spells?\s+convert\s+(\d+)%\s+of\s+fire\s+damage\s+to\s+chaos",
    re.I,
)
_IGNITE_CHAOS_RE = re.compile(
    r"ignite\s+(?:you\s+inflict|inflicted[^.\n]*)\s+deals\s+chaos\s+damage\s+instead",
    re.I,
)
_CONTRIB_RE = re.compile(
    r"\b(all|elemental|physical|fire|cold|lightning|chaos)\s+damage"
    r"(?:\s+from\s+(?:hits|fire\s+spells))?(?:\s+with\s+this\s+weapon)?"
    r"\s+(?:also\s+)?contributes?\s+to\s+([^\n.]+)",
    re.I,
)
_AGGRAVATED_BLEED_RE = re.compile(r"bleeding\s+you\s+inflict\s+is\s+aggravated", re.I)
_NON_OFFENSIVE_CONV_RE = re.compile(
    r"damage\s+taken|mana\s+cost|life\s+cost|maximum\s+life|evasion\s+rating|leech|parry|minion|on\s+you|energy\s+shield",
    re.I,
)
_ELEM_EXPAND: dict[str, tuple[str, ...]] = {
    "fire": ("fire",),
    "cold": ("cold",),
    "lightning": ("lightning",),
    "chaos": ("chaos",),
    "physical": ("physical",),
    "elemental": ("fire", "cold", "lightning"),
    "all": ("physical", "fire", "cold", "lightning", "chaos"),
}


def _extract_ailments_from_clause(clause: str) -> tuple[str, ...]:
    head = (clause or "").lower().split("instead of", 1)[0]
    found: list[str] = []
    if "ignite" in head or "flammability" in head:
        found.append("ignite")
    if "poison" in head:
        found.append("poison")
    if "bleed" in head:
        found.append("bleeding")
    if "shock" in head or "electrocute" in head or "electrocution" in head:
        found.append("shock")
    if "freeze" in head or "chill" in head:
        found.append("freeze")
    return tuple(dict.fromkeys(found))


def _fallback_extract_conversion_ailment_edges(
    game_data: GameData,
    db_path: Path | None,
    registry: InteractionRegistry,
) -> list[MechanicEdge]:
    """Direct fallback matching `game_combo_edges.extract_conversion_ailment_edges`."""
    edges: list[MechanicEdge] = []

    def _parse(lines: Sequence[str]) -> list[tuple[tuple[str, ...], str, tuple[str, ...], bool]]:
        conv_map: dict[str, set[str]] = defaultdict(set)
        ail_map: dict[str, set[str]] = defaultdict(set)
        spell_only_src: set[str] = set()
        full_low = "\n".join(lines).lower()
        spell_only_global = "fire spells" in full_low

        for raw_line in lines:
            line = str(raw_line or "").strip()
            if not line or _NON_OFFENSIVE_CONV_RE.search(line):
                continue
            if _FIRE_SPELLS_CHAOS_RE.search(line):
                conv_map["fire"].add("chaos")
                spell_only_src.add("fire")
            m_conv = _CONVERT_RE.search(line)
            if m_conv:
                conv_map[(m_conv.group(2) or "all").lower()].add(m_conv.group(3).lower())
            if _IGNITE_CHAOS_RE.search(line):
                conv_map["fire"].add("chaos")
                ail_map["fire"].add("ignite")
                if "fire spells" in line.lower():
                    spell_only_src.add("fire")
            for m_c in _CONTRIB_RE.finditer(line):
                src = m_c.group(1).lower()
                for a in _extract_ailments_from_clause(m_c.group(2)):
                    ail_map[src].add(a)
                if "fire spells" in line.lower():
                    spell_only_src.add(src)
            if _AGGRAVATED_BLEED_RE.search(line):
                ail_map["physical"].add("bleeding")

        specs: list[tuple[tuple[str, ...], str, tuple[str, ...], bool]] = []
        for src in sorted(set(conv_map) | set(ail_map)):
            dsts = sorted(conv_map.get(src, ()))
            ails = set(ail_map.get(src, ()))
            for d in dsts:
                ails.update(ail_map.get(d, ()))
            if not ails and dsts:
                for d in dsts:
                    if d == "fire":
                        ails.add("ignite")
                    elif d == "cold":
                        ails.add("freeze")
                    elif d == "lightning":
                        ails.add("shock")
                    elif d == "chaos":
                        ails.add("poison")
            if not ails:
                continue
            dst_lbl = dsts[0] if dsts else src
            specs.append((_ELEM_EXPAND.get(src, (src,)), dst_lbl, tuple(sorted(ails)), (src in spell_only_src) or spell_only_global))
        return specs

    for nid, nd in sorted(game_data.nodes.items()):
        if not nd.get("isKeystone"):
            continue
        kname = str(nd.get("name") or "").strip()
        if not kname:
            continue
        lines = [str(s) for s in (nd.get("stats") or [])]
        for src_elems, dst_elem, ails, spell_only in _parse(lines):
            for ail in ails:
                edges.append(
                    MechanicEdge(
                        kind="conversion_to_ailment_consumer",
                        source_kind="keystone",
                        source_name=kname,
                        bridge_name=f"convert:{src_elems[0]}->{dst_elem}",
                        target_kind="ailment",
                        target_name=ail,
                        metadata={
                            "source_elements": src_elems,
                            "target_element": dst_elem,
                            "unlocked_ailments": ails,
                            "spell_only": spell_only,
                            "minion_only": False,
                            "unique_category": "",
                            "keystone_node_id": int(nid),
                        },
                        rule_ids=(),
                        tier=1,
                    )
                )

    for u in sorted(game_data.uniques, key=lambda x: str(x.get("name", ""))):
        cat = str(u.get("category") or "").strip().lower()
        if cat in ("flask", "charm", "jewel"):
            continue
        uname = str(u.get("name") or "").strip()
        if not uname:
            continue
        lines = _active_unique_text(u.get("raw") or "").splitlines()
        for src_elems, dst_elem, ails, spell_only in _parse(lines):
            for ail in ails:
                edges.append(
                    MechanicEdge(
                        kind="conversion_to_ailment_consumer",
                        source_kind="unique",
                        source_name=uname,
                        bridge_name=f"convert:{src_elems[0]}->{dst_elem}",
                        target_kind="ailment",
                        target_name=ail,
                        metadata={
                            "source_elements": src_elems,
                            "target_element": dst_elem,
                            "unlocked_ailments": ails,
                            "spell_only": spell_only,
                            "minion_only": False,
                            "unique_category": cat,
                            "keystone_node_id": None,
                        },
                        rule_ids=(),
                        tier=1,
                    )
                )
    return edges


_WEAPON_CLASSES: frozenset[str] = frozenset({
    "Bow",
    "Crossbow",
    "Spear",
    "One Hand Sword",
    "Two Hand Sword",
    "One Hand Axe",
    "Two Hand Axe",
    "One Hand Mace",
    "Two Hand Mace",
    "Dagger",
    "Claw",
    "Flail",
    "Quarterstaff",
    "Staff",
    "Wand",
    "Sceptre",
    "Talisman",
    "TrapTool",
    "Trap",
})


def _infer_unique_weapon_class(game_data: GameData, base_name: str) -> str:
    if not base_name:
        return ""
    cache_attr = "_stage1_base_to_wclass"
    mapping = getattr(game_data, cache_attr, None)
    if mapping is None:
        mapping = {}
        for wclass, rows in game_data.bases_by_type.items():
            if wclass not in _WEAPON_CLASSES:
                continue
            for row in rows:
                bn = str(row.get("name") or "")
                if bn and bn not in mapping:
                    mapping[bn] = wclass
        setattr(game_data, cache_attr, mapping)
    return mapping.get(base_name, "")


def _fallback_extract_skill_granting_edges(
    game_data: GameData,
    db_path: Path | None,
    registry: InteractionRegistry,
) -> list[MechanicEdge]:
    """Direct fallback matching `game_combo_edges.extract_skill_granting_edges`."""
    from .pob_optimizer import _GRANT_RULES

    edges: list[MechanicEdge] = []

    # 3a. Skill-granting supports
    sup_grants: dict[str, tuple[str, ...]] = {}
    if sqlite3 is not None and db_path is not None and db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                ge_to_skill: dict[int, str] = {}
                for ge_rid, disp_name, eff_id in conn.execute(
                    """
                    SELECT ge.rid,
                           json_extract(a.data,'$.DisplayedName'),
                           json_extract(ge.data,'$.Id')
                    FROM records ge
                    LEFT JOIN records a ON a.source='ActiveSkills' AND a.rid = json_extract(ge.data,'$.ActiveSkill')
                    WHERE ge.source='GrantedEffects'
                    """
                ):
                    nm = str(disp_name or eff_id or "").strip()
                    if nm:
                        ge_to_skill[int(ge_rid)] = nm

                for row in conn.execute(
                    """
                    SELECT bit.label AS support_name,
                           json_extract(gme.data,'$.AdditionalGrantedEffects') AS granted_ge_ids_json
                    FROM records sg
                    JOIN records bit ON bit.source='BaseItemTypes' AND bit.rid = json_extract(sg.data,'$.BaseItemType')
                    JOIN records gme ON gme.source='GemEffects' AND gme.rid = json_extract(sg.data,'$.GemEffects[0]')
                    JOIN records ge ON ge.source='GrantedEffects' AND ge.rid = json_extract(gme.data,'$.GrantedEffect')
                    WHERE sg.source='SkillGems'
                      AND bit.label NOT LIKE '[DNT%'
                      AND json_extract(ge.data,'$.IsSupport') = 1
                      AND json_array_length(json_extract(gme.data,'$.AdditionalGrantedEffects')) > 0
                    """
                ):
                    sup_name = str(row[0] or "").strip()
                    if sup_name not in game_data.support_gems_by_name:
                        continue
                    try:
                        ge_ids = json.loads(row[1] or "[]")
                    except Exception:
                        ge_ids = []
                    granted_names = tuple(dict.fromkeys(ge_to_skill[int(gid)] for gid in ge_ids if int(gid) in ge_to_skill))
                    if granted_names:
                        sup_grants[sup_name] = granted_names
            finally:
                conn.close()
        except Exception:
            sup_grants = {}

    if not sup_grants:
        for sup in game_data.support_gems:
            if "grants_active_skill" in set(sup.tags):
                sup_grants[sup.name] = (sup.name,)

    for sup_name, granted_names in sorted(sup_grants.items()):
        sup = game_data.support_gems_by_name.get(sup_name)
        if sup is None:
            continue
        primary_grant = granted_names[0]
        matched = _match_registry_rules_by_names(registry, sup_name, primary_grant, source_kind="support")
        rids = (matched[0].id,) if matched else (f"unregistered_skill_granting_support:{sup_name}",)
        tier = matched[0].tier if matched else 2
        edges.append(
            MechanicEdge(
                kind="skill_granting_support",
                source_kind="support",
                source_name=sup_name,
                bridge_name=primary_grant,
                target_kind="support_host_type",
                target_name=",".join(sorted(sup.tags)),
                metadata={"is_lineage": bool(sup.is_lineage), "unlock_level": int(sup.unlock_level)},
                rule_ids=rids,
                tier=tier,
            )
        )

    # 3b. Skill-granting Ascendancy notables
    seen_asc: set[tuple[str, str, str]] = set()
    for nid, nd in sorted(game_data.nodes.items()):
        asc_name = str(nd.get("ascendancyName") or "").strip()
        notable_name = str(nd.get("name") or "").strip()
        if not asc_name or not notable_name:
            continue
        lines = [str(s) for s in (nd.get("stats") or [])]
        for vo in nd.get("variantOptions") or []:
            if isinstance(vo, dict):
                lines.extend(str(s) for s in (vo.get("stats") or []))
        for line in lines:
            m = _GRANTS_SKILL_RE.search(line)
            if not m:
                continue
            granted_gem = game_data.gems_by_name.get(m.group(1).strip())
            if granted_gem is None or granted_gem.is_support:
                continue
            key = (asc_name, notable_name, granted_gem.name)
            if key in seen_asc:
                continue
            seen_asc.add(key)

            if "attack hits inflict decay" in (granted_gem.description or "").lower():
                for (driver_name, role_name), rid in sorted(_GRANT_RULES.items()):
                    if role_name != "decay" or driver_name not in game_data.gems_by_name:
                        continue
                    edges.append(
                        MechanicEdge(
                            kind="skill_granting_ascendancy",
                            source_kind="ascendancy_notable",
                            source_name=notable_name,
                            bridge_name=granted_gem.name,
                            target_kind="skill",
                            target_name=driver_name,
                            metadata={"ascendancy_name": asc_name, "node_id": int(nid), "driver_role": "decay"},
                            rule_ids=(rid,),
                            tier=resolve_rules_tier((rid,), registry),
                        )
                    )
                continue

            matched = _match_registry_rules_by_names(registry, granted_gem.name, notable_name)
            rids = (matched[0].id,) if matched else (f"unregistered_skill_granting_ascendancy:{granted_gem.name}",)
            tier = matched[0].tier if matched else 2
            edges.append(
                MechanicEdge(
                    kind="skill_granting_ascendancy",
                    source_kind="ascendancy_notable",
                    source_name=notable_name,
                    bridge_name=granted_gem.name,
                    target_kind="skill",
                    target_name=granted_gem.name,
                    metadata={"ascendancy_name": asc_name, "node_id": int(nid)},
                    rule_ids=rids,
                    tier=tier,
                )
            )

    # 3c. Skill-granting Uniques
    gems_by_low = {nm.lower(): g for nm, g in game_data.gems_by_name.items()}
    seen_item: set[tuple[str, str]] = set()
    for u in sorted(game_data.uniques, key=lambda x: str(x.get("name", ""))):
        cat = str(u.get("category") or "").strip().lower()
        if cat in ("flask", "charm", "jewel"):
            continue
        uname = str(u.get("name") or "").strip()
        if not uname:
            continue
        for m in _GRANTS_SKILL_RE.finditer(_active_unique_text(u.get("raw") or "")):
            granted_gem = gems_by_low.get(m.group(1).strip().lower())
            if granted_gem is None or granted_gem.is_support:
                continue
            key = (uname, granted_gem.name)
            if key in seen_item:
                continue
            seen_item.add(key)
            rids = ("item_granted_main_skill",)
            edges.append(
                MechanicEdge(
                    kind="skill_granting_item",
                    source_kind="unique",
                    source_name=uname,
                    bridge_name=granted_gem.name,
                    target_kind="skill",
                    target_name=granted_gem.name,
                    metadata={
                        "unique_category": cat,
                        "unique_base": str(u.get("base") or ""),
                        "is_item_main_skill": bool(granted_synergies.is_item_main_skill(granted_gem)),
                    },
                    rule_ids=rids,
                    tier=resolve_rules_tier(rids, registry),
                )
            )

    return edges


def _fallback_extract_frenzy_consumer_skills(
    game_data: GameData,
    db_path: Path | None,
) -> list[str]:
    """Return sorted active skill names with `SkillConsumesFrenzyChargesOnUse`."""
    names: list[str] = []
    if sqlite3 is not None and db_path is not None and db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                for (gname,) in conn.execute(
                    """
                    SELECT DISTINCT bit.label
                    FROM records sg
                    JOIN records bit ON bit.source='BaseItemTypes' AND bit.rid = json_extract(sg.data,'$.BaseItemType')
                    JOIN records gme ON gme.source='GemEffects' AND gme.rid = json_extract(sg.data,'$.GemEffects[0]')
                    JOIN records ge ON ge.source='GrantedEffects' AND ge.rid = json_extract(gme.data,'$.GrantedEffect')
                    JOIN records a ON a.source='ActiveSkills' AND a.rid = json_extract(ge.data,'$.ActiveSkill')
                    JOIN skill_types st ON st.active_skill = a.rid
                    WHERE sg.source='SkillGems'
                      AND bit.label NOT LIKE '[DNT%'
                      AND json_extract(ge.data,'$.IsSupport') = 0
                      AND st.type_id = 'SkillConsumesFrenzyChargesOnUse'
                    ORDER BY bit.label ASC
                    """
                ):
                    nm = str(gname or "").strip()
                    if nm in game_data.active_gems_by_name:
                        names.append(nm)
            finally:
                conn.close()
        except Exception:
            names = []

    if not names:
        names = sorted(
            g.name
            for g in game_data.active_gems
            if game_data.gem_has_skill_type(g, "SkillConsumesFrenzyChargesOnUse")
        )
    return names


def _load_edges(
    kind: str,
    game_data: GameData,
    db_path: Path | None,
    registry: InteractionRegistry,
) -> Any:
    ckey = (id(game_data), str(db_path or ""), id(registry), kind)
    if ckey in _EDGE_CACHE:
        return _EDGE_CACHE[ckey]

    gce = _try_import_game_combo_edges()
    fn_map = {
        "energy_meta": ("extract_energy_meta_edges", _fallback_extract_energy_meta_edges),
        "conversion_ailment": ("extract_conversion_ailment_edges", _fallback_extract_conversion_ailment_edges),
        "skill_granting": ("extract_skill_granting_edges", _fallback_extract_skill_granting_edges),
        "frenzy_consumers": ("extract_frenzy_consumer_skills", None),
    }
    gce_name, fb_fn = fn_map[kind]
    result = None
    if gce is not None and hasattr(gce, gce_name):
        try:
            result = _call_gce(getattr(gce, gce_name), game_data, db_path, registry)
        except Exception:
            result = None
    if result is None:
        if kind == "frenzy_consumers":
            result = _fallback_extract_frenzy_consumer_skills(game_data, db_path)
        else:
            assert fb_fn is not None
            result = fb_fn(game_data, db_path, registry)
    _EDGE_CACHE[ckey] = result
    return result


# ---------------------------------------------------------------------------
# Pure Data-Driven Support & Ascendancy Helpers (Zero Hardcoded Names)
# ---------------------------------------------------------------------------


_ZERO_SPIRIT_RE = re.compile(r"cannot have spirit|embrace the darkness", re.I)
_COMPANION_TEXT_RE = re.compile(r"\bcompanions?\b", re.I)
_CONDITIONAL_SUPPORT_RE = re.compile(
    r"consume a corpse|consume their|consume a percentage|life flask|low life|full life|"
    r"struck with a damaging melee hit recently|remove all rage|based on your rage|"
    r"at the expense of all other damage types|consume freeze|consume shock|consume ignite|"
    r"consume elemental ailments|consume ailments|heavy stunning|reflecting them back to you",
    re.I,
)


def _asc_text_map(game_data: GameData) -> dict[str, str]:
    cache_attr = "_stage1_asc_text_map"
    cached = getattr(game_data, cache_attr, None)
    if cached is not None:
        return cached
    out: dict[str, list[str]] = defaultdict(list)
    for nd in game_data.nodes.values():
        asc = str(nd.get("ascendancyName") or "").strip()
        if not asc:
            continue
        out[asc].append(str(nd.get("name") or ""))
        out[asc].extend(str(s) for s in (nd.get("stats") or []))
        for vo in nd.get("variantOptions") or []:
            if isinstance(vo, dict):
                out[asc].append(str(vo.get("name") or ""))
                out[asc].extend(str(s) for s in (vo.get("stats") or []))
    res = {k: " ".join(v).lower() for k, v in out.items()}
    setattr(game_data, cache_attr, res)
    return res


def _is_zero_spirit_ascendancy(game_data: GameData, asc_name: str) -> bool:
    return bool(_ZERO_SPIRIT_RE.search(_asc_text_map(game_data).get(asc_name, "")))


def _asc_spell_leech_notable(game_data: GameData, asc_name: str) -> str:
    """Return an ascendancy notable granting Spell Damage Leeched as Life (e.g. Vitality Siphon), purely from tree.json."""
    cache_attr = "_stage1_asc_spell_leech_cache"
    cache = getattr(game_data, cache_attr, None)
    if cache is None:
        cache = {}
        for nd in game_data.nodes.values():
            aname = str(nd.get("ascendancyName") or "").strip()
            nname = str(nd.get("name") or "").strip()
            if not aname or not nname or not nd.get("isNotable"):
                continue
            txt = " ".join(str(s) for s in (nd.get("stats") or ())).lower()
            if "spell damage leeched as life" in txt:
                cache.setdefault(aname, nname)
        setattr(game_data, cache_attr, cache)
    return str(cache.get(asc_name, "") or "")


def _roman_rank(name: str) -> int:
    m = re.search(r"\b(III|II|I)\s*$", name)
    if not m:
        return 0
    return {"I": 1, "II": 2, "III": 3}[m.group(1)]


def _support_blocks_ailment(desc_low: str, ailment: str) -> bool:
    if re.search(r"cannot inflict elemental ailments|cannot inflict ailments", desc_low):
        return ailment in ("ignite", "shock", "freeze", "poison", "bleed")
    if ailment == "ignite" and re.search(r"cannot ignite|consume ignite|consume elemental ailments|deal no damage over time", desc_low):
        return True
    if ailment == "poison" and re.search(r"cannot poison|deal no damage over time", desc_low):
        return True
    if ailment == "bleed" and re.search(r"cannot cause bleeding|cannot bleed|instead of bleeding|deal no damage over time", desc_low):
        return True
    if ailment == "chaos_dot" and re.search(r"deal no damage over time|consume ailments", desc_low):
        return True
    if ailment in ("shock", "freeze") and re.search(r"consume freeze|consume shock|consume elemental ailments|cannot shock|cannot freeze", desc_low):
        return True
    return False


def _support_is_unverified_grant(sup: GemInfo, registry: InteractionRegistry) -> bool:
    if "grants_active_skill" not in set(sup.tags):
        return False
    matched = _match_registry_rules_by_names(registry, sup.name, source_kind="support")
    return not (matched and matched[0].is_verified)


def _build_support_buckets(
    game_data: GameData,
    registry: InteractionRegistry,
    *,
    max_level: int,
) -> dict[str, list[tuple[float, GemInfo]]]:
    """Pre-classify non-lineage supports once per run purely from gem description & tags."""
    buckets: dict[str, list[tuple[float, GemInfo]]] = defaultdict(list)
    for sup in game_data.support_gems:
        if sup.unlock_level > max_level or sup.is_lineage:
            continue
        desc_low = (sup.description or "").lower()
        if not desc_low or desc_low.startswith("dnt") or sup.name.lower().startswith(("dnt", "playtest", "prototype")):
            continue
        tags = set(sup.tags)
        unverified_grant = _support_is_unverified_grant(sup, registry)
        r_rank = _roman_rank(sup.name)
        lvl_tie = 0.01 * sup.unlock_level + 0.25 * r_rank

        # Energy meta supports
        if "energy" in desc_low and ("meta" in desc_low or "energy" in sup.name.lower()) and "energy shield" not in desc_low:
            score = 10.0 + (2.5 if "faster" in desc_low or "refund" in desc_low else 0.0) + lvl_tie
            buckets["energy"].append((score, sup))

        if unverified_grant:
            continue

        is_conditional = bool(_CONDITIONAL_SUPPORT_RE.search(desc_low))

        # Elemental ailment chance / effectiveness supports (for Energy Meta drivers)
        if not is_conditional and re.search(r"likely to (shock|ignite|freeze)|more effective at freezing|shocks more effective", desc_low):
            if "less often" not in desc_low:
                buckets["driver_ailment"].append((8.0 + lvl_tie, sup))
        if not is_conditional and re.search(r"likely to shock|shocks more effective", desc_low) and "less often" not in desc_low:
            buckets["shock"].append((9.0 + lvl_tie, sup))
        if not is_conditional and re.search(r"more effective at freezing|likely to freeze|freeze it inflicts to last longer", desc_low):
            buckets["freeze"].append((9.0 + lvl_tie, sup))

        # Crit supports (exclude supports that prevent crits or consume Rage)
        if not is_conditional and "critical" in desc_low and not re.search(r"prevent(?:ing)?[^.]{0,40}critical|cannot deal critical", desc_low):
            if re.search(r"critical hit chance|critical.*damage|critical weakness", desc_low):
                buckets["crit"].append((7.0 + (2.0 if "chance" in desc_low else 0.0) + lvl_tie, sup))

        # Cast / Attack speed, true skill duration, projectile speed
        if not is_conditional and re.search(r"cast faster", desc_low) and "cost of cast speed" not in desc_low:
            buckets["cast_speed"].append((7.0 + lvl_tie, sup))
        if not is_conditional and re.search(r"attack faster|higher attack speed", desc_low) and "cost of attack speed" not in desc_low:
            buckets["attack_speed"].append((7.0 + lvl_tie, sup))
        if not is_conditional and "making that duration longer" in desc_low:
            buckets["duration"].append((7.0 + lvl_tie, sup))
        if not is_conditional and re.search(r"projectiles travel faster", desc_low):
            buckets["proj_speed"].append((6.0 + lvl_tie, sup))

        # Ignite supports
        if not is_conditional and not _support_blocks_ailment(desc_low, "ignite"):
            ig_score = 0.0
            if re.search(r"likely to ignite|ignites? to deal more|ignites? to last longer|burning damage|flammability|potent ignite", desc_low):
                ig_score += 10.0
            elif "damage over time" in desc_low and "non-ailment" not in desc_low:
                ig_score += 8.0
            elif "fire" in tags and re.search(r"additional level|more fire|fire damage|exposure", desc_low):
                ig_score += 6.0
            if ig_score > 0.0:
                buckets["ignite"].append((ig_score + lvl_tie, sup))

        # Poison supports
        if not is_conditional and not _support_blocks_ailment(desc_low, "poison"):
            po_score = 0.0
            if re.search(r"potent poison|extra poison|more poison|poison magnitude|poison it applies", desc_low):
                po_score += 10.0
            elif "damage over time" in desc_low and "non-ailment" not in desc_low:
                po_score += 8.0
            elif ("chaos" in tags or "wither" in desc_low) and re.search(r"additional level|chaos|wither", desc_low):
                po_score += 6.0
            if po_score > 0.0:
                buckets["poison"].append((po_score + lvl_tie, sup))

        # Bleed supports
        if not is_conditional and not _support_blocks_ailment(desc_low, "bleed"):
            bl_score = 0.0
            if re.search(r"potent bleeding|more.*bleeding|aggravat|inflict bleeding|bleeding.*faster|bleeding.*last", desc_low):
                bl_score += 10.0
            elif "damage over time" in desc_low and "non-ailment" not in desc_low:
                bl_score += 8.0
            elif "physical" in tags and re.search(r"additional level|more physical|maximum physical", desc_low):
                bl_score += 5.5
            if bl_score > 0.0:
                buckets["bleed"].append((bl_score + lvl_tie, sup))

        # Chaos DoT / Decay supports
        if not is_conditional and not _support_blocks_ailment(desc_low, "chaos_dot"):
            cd_score = 0.0
            if re.search(r"non-ailment.*damage over time|more damage over time|more decay", desc_low):
                cd_score += 10.0
            elif "chaos" in tags and re.search(r"additional level|more chaos|wither", desc_low):
                cd_score += 6.5
            if cd_score > 0.0:
                buckets["chaos_dot"].append((cd_score + lvl_tie, sup))

        # Unconditional damage scaling supports (for trigger payloads, frenzy spenders, companions, grants)
        if not is_conditional and "payoff" not in tags:
            dmg_score = 0.0
            if "granting them an additional level" in desc_low:
                dmg_score += 9.0
            elif "area damage it deals to be higher" in desc_low:
                dmg_score += 8.5
            elif "boosting damage" in desc_low and not re.search(r"deal no|less damage|prevent(?:ing)?[^.]{0,40}critical", desc_low):
                dmg_score += 8.2
            elif re.search(r"more elemental damage|more spell damage|more attack damage|more chaos damage|more fire damage|more cold damage|more lightning damage|maximum physical damage", desc_low):
                if not re.search(r"deal no|less damage|prevent(?:ing)?[^.]{0,40}critical", desc_low):
                    dmg_score += 7.5
            elif "making it larger" in desc_low and "area" in tags:
                dmg_score += 6.0
            if dmg_score > 0.0:
                buckets["damage"].append((dmg_score + lvl_tie, sup))

        if "cascade" in desc_low:
            buckets["cascade"].append((8.0 + lvl_tie, sup))

    for k in buckets:
        buckets[k].sort(key=lambda pair: (-pair[0], pair[1].name))
    return buckets


def _support_matches_gem_damage_type(
    gem_tags: set[str],
    sup: GemInfo,
    offense_profile: str = "",
) -> bool:
    """Reject element-mismatched generic supports (e.g. Physical Heft on Cold Comet)."""
    sdesc = (sup.description or "").lower()
    stags = set(sup.tags)
    if "maximum physical damage" in sdesc or ("physical" in stags and "physical damage" in sdesc):
        if "physical" not in gem_tags:
            return False
    if "more elemental damage" in sdesc:
        if not (gem_tags & {"fire", "cold", "lightning"}) and offense_profile != "elemental_hit":
            return False
    if "cannot inflict elemental ailments" in sdesc:
        if offense_profile in ("ignite", "poison", "bleed", "elemental_hit"):
            return False
        if not (gem_tags & {"fire", "cold", "lightning"}):
            return False
    if "more spell damage" in sdesc and "spell" not in gem_tags:
        return False
    if "more attack damage" in sdesc and "attack" not in gem_tags:
        return False
    for elem in ("fire", "cold", "lightning", "chaos"):
        if f"more {elem} damage" in sdesc and elem not in gem_tags and offense_profile not in ("elemental_hit", "chaos_dot", "poison"):
            return False
    return True


def _pick_non_conflicting_supports(
    game_data: GameData,
    gem: GemInfo,
    scored_pool: Sequence[tuple[float, GemInfo]],
    *,
    limit: int,
    seed_supports: Sequence[GemInfo] = (),
    exclude_names_low: frozenset[str] = frozenset(),
    exclude_skill_types: tuple[str, ...] = (),
    offense_profile: str = "",
) -> list[GemInfo]:
    """Select up to `limit` compatible, family-disjoint supports from `scored_pool`."""
    chosen: list[GemInfo] = list(seed_supports)
    taken_names = {s.name.lower() for s in chosen} | set(exclude_names_low)
    taken_fams: set[str] = set()
    for s in chosen:
        taken_fams.update(support_family_keys(s))
    gem_tags = set(gem.tags)
    for _, sup in scored_pool:
        if len(chosen) >= limit:
            break
        if sup.name.lower() in taken_names:
            continue
        if exclude_skill_types and any(game_data.gem_has_skill_type(sup, st) for st in exclude_skill_types):
            continue
        if not _support_matches_gem_damage_type(gem_tags, sup, offense_profile=offense_profile):
            continue
        fams = support_family_keys(sup)
        if fams & taken_fams:
            continue
        if not game_data.can_support_gem(gem, sup):
            continue
        chosen.append(sup)
        taken_names.add(sup.name.lower())
        taken_fams.update(fams)
    return chosen


def _keystone_hop_distance(game_data: GameData, start_node_id: int, keystone_id: int) -> int:
    cache_attr = "_stage1_ks_hop_cache"
    cache = getattr(game_data, cache_attr, None)
    if cache is None:
        cache = {}
        setattr(game_data, cache_attr, cache)
    key = (int(start_node_id), int(keystone_id))
    if key in cache:
        return cache[key]
    hops = 999
    if start_node_id in game_data.main_graph and keystone_id in game_data.main_graph:
        try:
            hops = int(nx.shortest_path_length(game_data.main_graph, start_node_id, keystone_id))
        except Exception:
            hops = 999
    cache[key] = hops
    return hops


def _rank_archetype_ascs(
    game_data: GameData,
    arm_rows: Sequence[tuple[ClassInfo, AscendancyInfo, GemInfo]],
    affinity_cache: dict[tuple[str, str], float],
    *,
    bonus_keywords: tuple[str, ...] = (),
    require_spirit: bool = False,
    near_keystone_id: int | None = None,
) -> list[tuple[float, ClassInfo, AscendancyInfo, GemInfo]]:
    """Rank ascendancies for a skill purely from PoB2 affinity + notable text + tree distance."""
    asc_texts = _asc_text_map(game_data)
    scored: list[tuple[float, ClassInfo, AscendancyInfo, GemInfo]] = []
    for cls, asc, gem in arm_rows:
        if require_spirit and _is_zero_spirit_ascendancy(game_data, asc.name):
            continue
        akey = (asc.name, gem.name)
        aff = affinity_cache.get(akey)
        if aff is None:
            aff = compute_skill_ascendancy_affinity(gem, asc, cls, game_data)
            affinity_cache[akey] = aff
        if aff <= -50.0:
            continue
        bonus = 0.0
        txt = asc_texts.get(asc.name, "")
        for kw in bonus_keywords:
            if kw in txt:
                bonus += 1.5
        if near_keystone_id is not None:
            hops = _keystone_hop_distance(game_data, cls.start_node_id, near_keystone_id)
            if hops > 26:
                continue
            bonus += max(0.0, (24 - hops) * 0.4)
        scored.append((aff + bonus, cls, asc, gem))
    scored.sort(key=lambda r: (-r[0], r[2].name))
    return scored


def _has_caster_staff_bases(game_data: GameData) -> bool:
    return any(b.get("subType") != "Warstaff" for b in game_data.bases_by_type.get("Staff", ()))


def _effective_tags(game_data: GameData, gem: GemInfo) -> set[str]:
    prof = get_skill_profile(game_data, gem)
    return prof.effective_element_tags(gem)


# ---------------------------------------------------------------------------
# Family 1: Driver + Energy Meta + High-Cast-Time Triggerable Payload
# ---------------------------------------------------------------------------


def _generate_driver_energy_meta_packages(
    game_data: GameData,
    by_skill: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]],
    tier_cfg: BudgetTier,
    registry: InteractionRegistry,
    db_path: Path | None,
    support_buckets: dict[str, list[tuple[float, GemInfo]]],
    affinity_cache: dict[tuple[str, str], float],
    *,
    experimental_search: bool,
) -> list[tuple[float, Stage1Package]]:
    edges: list[MechanicEdge] = _load_edges("energy_meta", game_data, db_path, registry)
    if not edges:
        return []

    max_spirit = 100 if tier_cfg.rare_tier in ("ssf", "super_budget", "starter") else 160
    has_staff = _has_caster_staff_bases(game_data)

    # Group valid `(driver, host, payload)` edges by host for balanced selection
    edges_by_host: dict[str, list[MechanicEdge]] = defaultdict(list)
    for edge in edges:
        etier = max(int(edge.tier), resolve_rules_tier(edge.rule_ids, registry))
        if etier >= 3 or (etier == 2 and not experimental_search):
            continue
        host_name = str(edge.bridge_name or "").strip()
        driver_name = str(edge.source_name or "").strip()
        payload_name = str(edge.target_name or "").strip()
        h_gem = game_data.gems_by_name.get(host_name)
        d_gem = game_data.gems_by_name.get(driver_name)
        p_gem = game_data.gems_by_name.get(payload_name)
        if h_gem is None or d_gem is None or p_gem is None:
            continue
        if driver_name not in by_skill or driver_name == payload_name:
            continue
        if (
            h_gem.unlock_level > tier_cfg.character_level
            or d_gem.unlock_level > tier_cfg.character_level
            or p_gem.unlock_level > tier_cfg.character_level
        ):
            continue
        if h_gem.spirit_cost > max_spirit or d_gem.spirit_cost > 0:
            continue
        if not energy_trigger.can_drive(d_gem) or not energy_trigger.is_payload(game_data, p_gem):
            continue
        edges_by_host[host_name].append(edge)

    if not edges_by_host:
        return []

    by_host_pkgs: list[list[tuple[float, Stage1Package]]] = []
    seen_ids: set[str] = set()

    for host_name, h_edges in sorted(edges_by_host.items()):
        h_gem = game_data.gems_by_name[host_name]
        h_low = host_name.lower()
        is_crit_host = "crit" in h_low
        is_ailment_host = any(k in h_low for k in ("ailment", "shock", "freeze", "ignite", "elemental"))

        energy_sups = _pick_non_conflicting_supports(
            game_data, h_gem, support_buckets["energy"], limit=2
        )

        # Group by driver, keeping top 2 highest-cast-time payloads per driver
        by_drv: dict[str, list[MechanicEdge]] = defaultdict(list)
        for e in h_edges:
            by_drv[e.source_name].append(e)

        host_bucket: list[tuple[float, Stage1Package]] = []
        driver_rank_list: list[tuple[float, str, list[MechanicEdge]]] = []
        for d_name, d_edges in by_drv.items():
            d_gem = game_data.gems_by_name[d_name]
            dtags = _effective_tags(game_data, d_gem)
            ct = float(d_gem.cast_time or 0.75)
            dscore = (
                (3.0 if "spell" in dtags else 1.0)
                + (2.5 if "projectile" in dtags else 0.0)
                + (2.0 if ("duration" in dtags and "projectile" in dtags) else 0.0)
                + (2.0 if "repeatable" in dtags else 0.0)
                + (1.5 if "chaining" in dtags else 0.0)
                + max(0.0, (1.1 - ct) * 3.0)
            )
            driver_rank_list.append((dscore, d_name, d_edges))
        driver_rank_list.sort(key=lambda r: (-r[0], r[1]))

        for d_idx, (dscore, driver_name, d_edges) in enumerate(driver_rank_list[:8]):
            driver_gem = game_data.gems_by_name[driver_name]
            dtags = _effective_tags(game_data, driver_gem)

            # Top 2 payloads by cast time (Comet 2.4s, Eye of Winter 2.0s, Fireball 1.2s, etc.)
            d_edges.sort(
                key=lambda e: (
                    -int((e.metadata or {}).get("payload_cast_time_ms") or round(float(game_data.gems_by_name[e.target_name].cast_time or 0) * 1000)),
                    "duration" in set(game_data.gems_by_name[e.target_name].tags),
                    e.target_name,
                )
            )
            top_p_edges = d_edges[:2]

            # Build driver supports purely from gems.json
            if is_ailment_host:
                ail_pool: list[tuple[float, GemInfo]] = []
                for s in energy_trigger._ailment_supports(game_data, driver_gem, tier_cfg.character_level):
                    sl = s.name.lower()
                    if "ignite" in sl and "fire" not in dtags:
                        continue
                    if "shock" in sl and "lightning" not in dtags:
                        continue
                    if "freeze" in sl and "cold" not in dtags:
                        continue
                    ail_pool.append((12.0 + 0.2 * _roman_rank(s.name), s))
                if "cold" in dtags:
                    ail_pool.extend(support_buckets["freeze"])
                if "lightning" in dtags:
                    ail_pool.extend(support_buckets["shock"])
                if "fire" in dtags:
                    ail_pool.extend(support_buckets["ignite"])
                ail_pool.sort(key=lambda r: (-r[0], r[1].name))
                extra_pool = (
                    support_buckets["duration"] + support_buckets["proj_speed"] + support_buckets["cast_speed"]
                    if ("duration" in dtags and "projectile" in dtags)
                    else support_buckets["cast_speed"] + support_buckets["attack_speed"]
                )
                d_sups = _pick_non_conflicting_supports(
                    game_data,
                    driver_gem,
                    ail_pool[:10] + extra_pool,
                    limit=min(3, tier_cfg.support_slots),
                    exclude_names_low=energy_trigger.NO_AILMENTS,
                )
            else:
                d_sups = _pick_non_conflicting_supports(
                    game_data,
                    driver_gem,
                    support_buckets["crit"] + support_buckets["cast_speed"] + support_buckets["attack_speed"],
                    limit=min(3, tier_cfg.support_slots),
                )

            bonus_kws = (
                ("critical", "spell", "cast speed", "mana", "trigger")
                if is_crit_host
                else ("elemental", "ailment", "shock", "freeze", "ignite", "spell", "mana", "cast speed")
            )
            ranked_ascs = _rank_archetype_ascs(
                game_data,
                by_skill[driver_name],
                affinity_cache,
                bonus_keywords=bonus_kws,
                require_spirit=True,
            )
            if not ranked_ascs:
                continue

            is_unrestricted_spell = (not driver_gem.weapon_types) and ("spell" in dtags)
            base_weapon = _weapon_type_for_skill(driver_gem, game_data)
            weapon_choices: tuple[str, ...] = (
                ("Staff", "Wand") if (is_unrestricted_spell and has_staff) else (base_weapon,)
            )

            for p_idx, p_edge in enumerate(top_p_edges):
                p_gem = game_data.gems_by_name[p_edge.target_name]
                payload_sups = _pick_non_conflicting_supports(
                    game_data,
                    p_gem,
                    support_buckets["damage"] + support_buckets["crit"],
                    limit=min(4, max(2, tier_cfg.support_slots - 1)),
                    seed_supports=energy_sups,
                    exclude_names_low=energy_trigger.NO_AILMENTS if is_ailment_host else frozenset(),
                )
                trigger_sup_names = tuple(s.name for s in payload_sups)

                rule_ids = list(p_edge.rule_ids)
                if driver_gem.name.lower() == "spark":
                    sr = registry.get("spark_repeat_hits")
                    if sr is not None and sr.is_verified:
                        rule_ids.append(sr.id)
                eff_tier = max(int(p_edge.tier), resolve_rules_tier(rule_ids, registry))

                for a_idx, (asc_score, _, asc, _) in enumerate(ranked_ascs[:2]):
                    # Offer BOTH Staff and Wand on the primary driver+payload pair
                    w_list = weapon_choices if (d_idx < 4 and p_idx == 0 and a_idx == 0) else (weapon_choices[(d_idx + a_idx) % len(weapon_choices)],)
                    for wfam in w_list:
                        def_prof = _defense_profile_for_gem(driver_gem, asc.name)
                        off_prof = "hit_crit" if (is_crit_host or "spell" in dtags) else "elemental_hit"
                        pkg = _build_package(
                            family="driver_energy_meta",
                            label=f"{asc.name} {driver_gem.name} -> {host_name} ({p_gem.name}) [{wfam}]",
                            ascendancy_name=asc.name,
                            main_skill=driver_gem.name,
                            weapon_family=wfam,
                            dual_wield=False,
                            offense_profile=off_prof,
                            defense_profile=def_prof,
                            locked_supports=[s.name for s in d_sups],
                            locked_spirit_gems=(host_name,),
                            trigger_payload=p_gem.name,
                            trigger_supports=trigger_sup_names,
                            rule_ids=rule_ids,
                            tier=eff_tier,
                        )
                        if pkg.id in seen_ids:
                            continue
                        seen_ids.add(pkg.id)
                        prio = (
                            (28.0 if eff_tier == 1 else 6.0)
                            + dscore
                            + asc_score * 0.4
                            + float(p_gem.cast_time or 0.0) * 4.0
                            + (1.5 if wfam == "Staff" else 0.0)
                            - p_idx * 3.0
                            - a_idx * 2.0
                        )
                        host_bucket.append((prio, pkg))

        if host_bucket:
            host_bucket.sort(key=lambda r: (-r[0], r[1].id))
            by_host_pkgs.append(host_bucket)

    # Interleave across Energy Meta hosts (CoEA, CoC, and experimental hosts)
    by_host_pkgs.sort(key=lambda b: (-b[0][0], b[0][1].id))
    interleaved: list[tuple[float, Stage1Package]] = []
    max_len = max((len(b) for b in by_host_pkgs), default=0)
    for idx in range(max_len):
        for bucket in by_host_pkgs:
            if idx < len(bucket):
                interleaved.append(bucket[idx])
    return interleaved


# ---------------------------------------------------------------------------
# Family 2: Conversion Unique / Keystone -> Unlocked Ailment / Consumer Chain
# ---------------------------------------------------------------------------


def _canonical_ailment(raw: str) -> str:
    low = (raw or "").strip().lower()
    if "ignite" in low:
        return "ignite"
    if "poison" in low:
        return "poison"
    if "bleed" in low:
        return "bleed"
    if "freeze" in low or "chill" in low:
        return "freeze"
    if "shock" in low or "electrocute" in low:
        return "shock"
    return low


def _generate_conversion_ailment_packages(
    game_data: GameData,
    by_skill: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]],
    economy: EconomySnapshot,
    tier_cfg: BudgetTier,
    registry: InteractionRegistry,
    db_path: Path | None,
    support_buckets: dict[str, list[tuple[float, GemInfo]]],
    affinity_cache: dict[tuple[str, str], float],
    *,
    experimental_search: bool,
) -> list[tuple[float, Stage1Package]]:
    edges: list[MechanicEdge] = _load_edges("conversion_ailment", game_data, db_path, registry)
    if not edges:
        return []

    # Separate ailment edges from optional Energy-Meta consumer flags per `(source_kind, source_name)`
    grouped: dict[tuple[str, str], list[MechanicEdge]] = defaultdict(list)
    coea_enabled_sources: set[tuple[str, str]] = set()

    for edge in edges:
        etier = max(int(edge.tier), resolve_rules_tier(edge.rule_ids, registry))
        if etier >= 3 or (etier == 2 and not experimental_search):
            continue
        if edge.source_kind == "unique":
            if tier_cfg.is_ssf or not tier_cfg.allow_uniques or tier_cfg.max_uniques < 1:
                continue
            if edge.source_name not in game_data.uniques_by_name:
                continue
            if float(economy.price_of_unique(edge.source_name, default_divines=3.0)) > tier_cfg.max_divines + 1e-9:
                continue
        if edge.target_kind == "skill" and edge.target_name == "Cast on Elemental Ailment":
            coea_enabled_sources.add((edge.source_kind, edge.source_name))
            continue
        if edge.target_kind != "ailment":
            continue
        grouped[(edge.source_kind, edge.source_name)].append(edge)

    if not grouped:
        return []

    coea_gem = game_data.gems_by_name.get("Cast on Elemental Ailment")
    coea_rule = registry.get(energy_trigger.RULE)
    coea_verified = bool(
        coea_gem is not None
        and coea_gem.unlock_level <= tier_cfg.character_level
        and coea_rule is not None
        and coea_rule.is_verified
    )
    top_payload = max(
        (g for g in game_data.active_gems if g.unlock_level <= tier_cfg.character_level and energy_trigger.is_payload(game_data, g)),
        key=lambda g: (float(g.cast_time or 0.0), "duration" not in set(g.tags), g.name),
        default=None,
    )
    coea_energy_sups = (
        tuple(s.name for s in _pick_non_conflicting_supports(game_data, coea_gem, support_buckets["energy"], limit=2))
        if coea_gem is not None
        else ()
    )

    # Pre-index eligible skills once for fallback matching when `compatible_skills` is absent
    skill_meta: list[tuple[GemInfo, set[str]]] = []
    for sk_name, rows in sorted(by_skill.items()):
        gem = rows[0][2]
        if gem.unlock_level > tier_cfg.character_level or gem.spirit_cost > 0 or gem.from_item:
            continue
        etags = _effective_tags(game_data, gem)
        if etags & {"curse", "mark", "buff", "aura", "warcry", "minion", "travel", "movement"}:
            continue
        if not (etags & {"spell", "attack"}):
            continue
        skill_meta.append((gem, etags))

    by_source_pkgs: list[list[tuple[float, Stage1Package]]] = []
    seen_ids: set[str] = set()

    for (src_kind, src_name), s_edges in sorted(grouped.items()):
        src_bucket: list[tuple[float, Stage1Package]] = []
        seen_ail_keys: set[tuple[tuple[str, ...], str]] = set()
        u_meta = game_data.uniques_by_name.get(src_name) if src_kind == "unique" else None
        weapon_class = _infer_unique_weapon_class(game_data, str(u_meta.get("base") or "")) if u_meta else ""

        for edge in s_edges:
            meta = edge.metadata or {}
            if meta.get("minion_only"):
                continue
            raw_src_elems = meta.get("source_elements")
            if raw_src_elems:
                src_elems = tuple(str(x).lower() for x in raw_src_elems)
            else:
                se = str(meta.get("src_element") or "all").lower()
                src_elems = _ELEM_EXPAND.get(se, (se,))
            dst_elem = str(meta.get("target_element") or meta.get("dst_element") or "").lower()
            unlocked_ail = _canonical_ailment(edge.target_name)
            spell_only = bool(meta.get("spell_only", False))
            category = str(meta.get("unique_category") or meta.get("category") or "").lower()
            node_id = meta.get("keystone_node_id") or meta.get("node_id")

            dedup_key = (src_elems, unlocked_ail)
            if dedup_key in seen_ail_keys:
                continue
            seen_ail_keys.add(dedup_key)

            # Candidate skills: use W1's `compatible_skills` when provided, filtered to `by_skill`
            compat_names = [
                nm for nm in (meta.get("compatible_skills") or ())
                if nm in by_skill and game_data.gems_by_name.get(nm) is not None
                and game_data.gems_by_name[nm].unlock_level <= tier_cfg.character_level
                and game_data.gems_by_name[nm].spirit_cost == 0
            ]
            matched_skills: list[tuple[float, GemInfo, set[str]]] = []
            if compat_names:
                for nm in compat_names:
                    gem = game_data.gems_by_name[nm]
                    etags = _effective_tags(game_data, gem)
                    if etags & {"curse", "mark", "buff", "aura", "warcry", "minion", "travel", "movement"}:
                        continue
                    ct = float(gem.cast_time or 0.75)
                    sk_score = (
                        (ct * 3.0 + (2.0 if "area" in etags or "channelling" in etags else 0.0))
                        if unlocked_ail in ("ignite", "bleed")
                        else ((2.5 if "projectile" in etags or "repeatable" in etags else 1.0) + max(0.0, (1.1 - ct) * 2.5))
                    )
                    matched_skills.append((sk_score, gem, etags))
            else:
                src_set = set(src_elems)
                for gem, etags in skill_meta:
                    if spell_only and "spell" not in etags:
                        continue
                    if not (etags & src_set):
                        continue
                    if category == "quiver" and "Bow" not in (gem.weapon_types or ()):
                        continue
                    if weapon_class:
                        if gem.weapon_types:
                            if weapon_class not in gem.weapon_types:
                                continue
                        elif weapon_class not in ("Wand", "Staff", "Sceptre") or "spell" not in etags:
                            continue
                    ct = float(gem.cast_time or 0.75)
                    sk_score = (
                        (ct * 3.0 + (2.0 if "area" in etags or "channelling" in etags else 0.0))
                        if unlocked_ail in ("ignite", "bleed")
                        else ((2.5 if "projectile" in etags or "repeatable" in etags else 1.0) + max(0.0, (1.1 - ct) * 2.5))
                    )
                    matched_skills.append((sk_score, gem, etags))

            matched_skills.sort(key=lambda r: (-r[0], r[1].name))
            for sk_score, gem, etags in matched_skills[:2]:
                if unlocked_ail == "ignite":
                    off_prof = "ignite"
                    sup_pool = support_buckets["ignite"] + (support_buckets["chaos_dot"] if "chaos" in dst_elem else [])
                elif unlocked_ail == "poison":
                    off_prof = "poison"
                    sup_pool = support_buckets["poison"] + support_buckets["chaos_dot"]
                elif unlocked_ail == "bleed":
                    off_prof = "bleed"
                    sup_pool = support_buckets["bleed"]
                else:
                    off_prof = "elemental_hit" if "attack" in etags else "hit_crit"
                    sup_pool = support_buckets.get(unlocked_ail, []) + support_buckets["damage"]

                sups = _pick_non_conflicting_supports(
                    game_data,
                    gem,
                    sup_pool,
                    limit=min(3, tier_cfg.support_slots),
                    offense_profile=off_prof,
                )
                if not sups:
                    continue

                attach_trigger = bool(
                    coea_verified
                    and top_payload is not None
                    and top_payload.name != gem.name
                    and ((src_kind, src_name) in coea_enabled_sources or unlocked_ail in ("freeze", "shock", "ignite"))
                    and unlocked_ail in ("freeze", "shock", "ignite")
                    and "spell" in etags
                    and energy_trigger.can_drive(gem)
                    and float(gem.cast_time or 0.75) <= 0.9
                )

                bonus_kws = tuple(x for x in (unlocked_ail, dst_elem, "ailment", "chaos" if "chaos" in dst_elem else "") if x)
                ranked_ascs = _rank_archetype_ascs(
                    game_data,
                    by_skill[gem.name],
                    affinity_cache,
                    bonus_keywords=bonus_kws,
                    require_spirit=attach_trigger,
                    near_keystone_id=int(node_id) if (src_kind == "keystone" and node_id is not None) else None,
                )
                if not ranked_ascs:
                    continue
                asc_score, _, asc, _ = ranked_ascs[0]

                rule_ids = list(edge.rule_ids)
                spirit_gems: tuple[str, ...] = ()
                trig_payload = ""
                trig_sups: tuple[str, ...] = ()
                if attach_trigger and coea_gem is not None and top_payload is not None:
                    spirit_gems = (coea_gem.name,)
                    trig_payload = top_payload.name
                    trig_sups = coea_energy_sups
                    rule_ids.append(energy_trigger.RULE)

                eff_tier = max(int(edge.tier), resolve_rules_tier(rule_ids, registry))
                wfam = weapon_class or _weapon_type_for_skill(gem, game_data)
                def_prof = _defense_profile_for_gem(gem, asc.name)
                pkg = _build_package(
                    family="conversion_ailment_chain",
                    label=f"{asc.name} {gem.name} + {src_name} ({unlocked_ail})",
                    ascendancy_name=asc.name,
                    main_skill=gem.name,
                    weapon_family=wfam,
                    offense_profile=off_prof,
                    defense_profile=def_prof,
                    locked_uniques=(src_name,) if src_kind == "unique" else (),
                    locked_keystones=(src_name,) if src_kind == "keystone" else (),
                    locked_supports=[s.name for s in sups],
                    locked_spirit_gems=spirit_gems,
                    trigger_payload=trig_payload,
                    trigger_supports=trig_sups,
                    rule_ids=rule_ids,
                    tier=eff_tier,
                )
                if pkg.id in seen_ids:
                    continue
                seen_ids.add(pkg.id)
                prio = (
                    (22.0 if eff_tier == 1 else 5.0)
                    + sk_score
                    + asc_score * 0.35
                    + (3.0 if "chaos" in dst_elem else 0.0)
                    + (2.5 if src_kind == "keystone" else 0.0)
                    + (2.0 if attach_trigger else 0.0)
                )
                src_bucket.append((prio, pkg))

        if src_bucket:
            src_bucket.sort(key=lambda r: (-r[0], r[1].id))
            by_source_pkgs.append(src_bucket[:2])

    # Round-robin across conversion sources so every keystone & unique gets fair representation
    by_source_pkgs.sort(key=lambda b: (-b[0][0], b[0][1].id))
    interleaved: list[tuple[float, Stage1Package]] = []
    max_len = max((len(b) for b in by_source_pkgs), default=0)
    for idx in range(max_len):
        for bucket in by_source_pkgs:
            if idx < len(bucket):
                p, pkg = bucket[idx]
                interleaved.append((p - idx * 6.0, pkg))
    return interleaved


# ---------------------------------------------------------------------------
# Family 3: Ailment / DoT Core (Skill + Top 3 Ailment Supports + Partner)
# ---------------------------------------------------------------------------


def _generate_ailment_dot_packages(
    game_data: GameData,
    by_skill: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]],
    tier_cfg: BudgetTier,
    registry: InteractionRegistry,
    support_buckets: dict[str, list[tuple[float, GemInfo]]],
    affinity_cache: dict[tuple[str, str], float],
    *,
    one_button: bool,
    experimental_search: bool,
) -> list[tuple[float, Stage1Package]]:
    sg = get_synergy_graph(game_data)
    profile_buckets: dict[str, list[tuple[float, Stage1Package]]] = defaultdict(list)
    seen_ids: set[str] = set()

    for sk_name, rows in sorted(by_skill.items()):
        gem = rows[0][2]
        if gem.unlock_level > tier_cfg.character_level or gem.spirit_cost > 0 or gem.from_item:
            continue
        etags = _effective_tags(game_data, gem)
        if etags & {"curse", "mark", "buff", "aura", "warcry", "minion", "travel", "movement"}:
            continue
        desc_low = (gem.description or "").lower()
        prof = get_skill_profile(game_data, gem)
        base_rec = prof.best

        candidate_profiles: list[tuple[str, float]] = []
        elig_all = set(eligible_offense_profiles(gem, ""))
        if "ignite" in elig_all and (
            "ignite" in desc_low
            or "burning" in desc_low
            or float(base_rec.ignite_chance or 0.0) >= 15.0
            or ("fire" in etags and bool(etags & {"channelling", "merging", "ammunition", "grenade", "area"}))
        ):
            ig_aff = (4.0 if ("ignite" in desc_low or "burning" in desc_low) else 2.0) + (
                4.0 if oil_rotation.oil_partner(game_data, gem) is not None else 0.0
            ) + float(gem.cast_time or 0.75)
            candidate_profiles.append(("ignite", ig_aff))

        if "poison" in elig_all and (
            "poison" in etags
            or "poison" in desc_low
            or float(base_rec.poison_chance or 0.0) >= 15.0
            or gas_rotation.growing_cloud(game_data, gem) is not None
        ):
            po_aff = (4.5 if ("poison" in etags or "poison" in desc_low) else 2.0) + (
                4.0 if gas_rotation.growing_cloud(game_data, gem) is not None else 0.0
            )
            candidate_profiles.append(("poison", po_aff))

        if "bleed" in elig_all and (
            "bleed" in etags
            or "bleed" in desc_low
            or "blood loss" in desc_low
            or float(base_rec.bleed_chance or 0.0) >= 15.0
        ):
            bl_aff = 4.0 if ("bleed" in etags or "bleeding" in desc_low) else 2.5
            candidate_profiles.append(("bleed", bl_aff))

        if "chaos_dot" in elig_all and (
            ("chaos" in etags and "duration" in etags)
            or "damage over time" in desc_low
            or "decay" in desc_low
        ):
            cd_aff = 4.5 if ("chaos" in etags and "duration" in etags) else 3.0
            candidate_profiles.append(("chaos_dot", cd_aff))

        if not candidate_profiles:
            continue

        weapon = _weapon_type_for_skill(gem, game_data)
        for off_prof, skill_aff in candidate_profiles:
            sups = _pick_non_conflicting_supports(
                game_data,
                gem,
                support_buckets[off_prof],
                limit=min(3, tier_cfg.support_slots),
                offense_profile=off_prof,
            )
            if len(sups) < 2:
                continue

            partner_name = ""
            partner_sups: tuple[str, ...] = ()
            rule_ids: list[str] = []
            pkg_tier = 1

            if not one_button:
                if off_prof == "ignite":
                    oil = oil_rotation.oil_partner(game_data, gem)
                    if oil is not None and oil.unlock_level <= tier_cfg.character_level:
                        partner_name = oil.name
                        rule_ids.append(oil_rotation.RULE)
                        partner_sups = tuple(
                            s.name
                            for s in _pick_non_conflicting_supports(
                                game_data, oil, support_buckets["duration"] + support_buckets["ignite"], limit=2
                            )
                        )
                if not partner_name and off_prof == "poison":
                    cloud = gas_rotation.growing_cloud(game_data, gem)
                    if cloud is not None and cloud.unlock_level <= tier_cfg.character_level:
                        partner_name = cloud.name
                        rule_ids.append("toxic_growth_outside_poison")
                        partner_sups = tuple(
                            s.name
                            for s in _pick_non_conflicting_supports(
                                game_data, cloud, support_buckets["duration"] + support_buckets["poison"], limit=2
                            )
                        )
                if not partner_name:
                    wanted_mechs = {
                        "ignite": {"ignite", "poison_gas"},
                        "poison": {"poison_gas", "pustule_growth"},
                        "bleed": {"bleed_payoff", "armour_break"},
                        "chaos_dot": {"chaos_dot", "decay"},
                    }[off_prof]
                    for pair in sg.candidate_combo_partners(gem, one_button=False, limit=4, weapon_type=weapon):
                        if pair.mechanic not in wanted_mechs:
                            continue
                        pgem = game_data.gems_by_name.get(pair.partner_skill)
                        if pgem is None or pgem.unlock_level > tier_cfg.character_level:
                            continue
                        rtier, rrule = classify_interaction_tier(
                            gem.name, pgem.name, registry, producer_tags=etags, consumer_tags=set(pgem.tags)
                        )
                        if rrule is None:
                            rtier, rrule = classify_interaction_tier(
                                pgem.name, gem.name, registry, producer_tags=set(pgem.tags), consumer_tags=etags
                            )
                        if rrule is not None:
                            if rtier >= 3:
                                continue
                            if rtier == 2 and not experimental_search:
                                continue
                            rule_ids.append(rrule.id)
                            pkg_tier = max(pkg_tier, rtier)
                        partner_name = pgem.name
                        partner_sups = tuple(
                            s.name
                            for s in _pick_non_conflicting_supports(
                                game_data, pgem, support_buckets["duration"] + support_buckets[off_prof], limit=2
                            )
                        )
                        break

            eff_tier = max(pkg_tier, resolve_rules_tier(rule_ids, registry))
            if eff_tier >= 3 or (eff_tier == 2 and not experimental_search):
                continue

            bonus_kws = {
                "ignite": ("ignite", "fire", "elemental", "burning"),
                "poison": ("poison", "chaos", "wither", "flask"),
                "bleed": ("bleed", "physical", "impale", "blood"),
                "chaos_dot": ("chaos", "wither", "curse", "damage over time"),
            }[off_prof]
            ranked_ascs = _rank_archetype_ascs(
                game_data, rows, affinity_cache, bonus_keywords=bonus_kws
            )
            if not ranked_ascs:
                continue
            asc_score, _, asc, _ = ranked_ascs[0]
            def_prof = _defense_profile_for_gem(gem, asc.name)
            req_notable = _asc_spell_leech_notable(game_data, asc.name) if ("spell" in etags and "attack" not in etags) else ""
            label_tail = f" + {partner_name}" if partner_name else ""
            pkg = _build_package(
                family="ailment_dot_core",
                label=f"{asc.name} {gem.name} ({off_prof}){label_tail}",
                ascendancy_name=asc.name,
                main_skill=gem.name,
                weapon_family=weapon,
                offense_profile=off_prof,
                defense_profile=def_prof,
                required_ascendancy_notable=req_notable,
                locked_supports=[s.name for s in sups],
                partner_skill=partner_name,
                locked_partner_supports=partner_sups,
                rule_ids=rule_ids,
                tier=eff_tier,
            )
            if pkg.id in seen_ids:
                continue
            seen_ids.add(pkg.id)
            prio = (20.0 if eff_tier == 1 else 6.0) + skill_aff + asc_score * 0.35 + (3.5 if partner_name else 0.0)
            profile_buckets[off_prof].append((prio, pkg))

    for k in profile_buckets:
        profile_buckets[k].sort(key=lambda r: (-r[0], r[1].id))
    ordered_keys = sorted(profile_buckets.keys())
    interleaved: list[tuple[float, Stage1Package]] = []
    max_len = max((len(profile_buckets[k]) for k in ordered_keys), default=0)
    for idx in range(max_len):
        for k in ordered_keys:
            if idx < len(profile_buckets[k]):
                p, pkg = profile_buckets[k][idx]
                interleaved.append((p - idx * 0.5, pkg))
    return interleaved


# ---------------------------------------------------------------------------
# Family 4: Skill-Granting Cores (Supports, Ascendancy Notables, Uniques)
# ---------------------------------------------------------------------------


def _find_uniques_matching_text(game_data: GameData, pattern: str) -> list[str]:
    rx = re.compile(pattern, re.I)
    return sorted(
        str(u["name"])
        for u in game_data.uniques
        if u.get("name") and rx.search(_active_unique_text(u.get("raw") or ""))
    )


def _generate_skill_granting_packages(
    game_data: GameData,
    archetypes: Sequence[tuple[ClassInfo, AscendancyInfo, GemInfo]],
    by_skill: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]],
    by_asc: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]],
    economy: EconomySnapshot,
    tier_cfg: BudgetTier,
    registry: InteractionRegistry,
    db_path: Path | None,
    support_buckets: dict[str, list[tuple[float, GemInfo]]],
    affinity_cache: dict[tuple[str, str], float],
    *,
    one_button: bool,
    experimental_search: bool,
) -> list[tuple[float, Stage1Package]]:
    edges: list[MechanicEdge] = _load_edges("skill_granting", game_data, db_path, registry)
    if not edges:
        return []

    sg = get_synergy_graph(game_data)
    no_delay_uniques = _find_uniques_matching_text(game_data, r"curses have no activation delay")

    verified_curse_grant_sups: list[tuple[GemInfo, str]] = []
    for edge in edges:
        if edge.kind != "skill_granting_support":
            continue
        sup = game_data.support_gems_by_name.get(edge.source_name)
        if sup is None or "curse" not in (sup.description or "").lower():
            continue
        etier = max(int(edge.tier), resolve_rules_tier(edge.rule_ids, registry))
        if etier == 1 and edge.rule_ids:
            verified_curse_grant_sups.append((sup, edge.rule_ids[0]))

    tier1_out: list[tuple[float, Stage1Package]] = []
    tier2_out: list[tuple[float, Stage1Package]] = []
    seen_ids: set[str] = set()

    def _emit(prio: float, pkg: Stage1Package) -> None:
        if pkg.id in seen_ids:
            return
        seen_ids.add(pkg.id)
        if pkg.tier == 1:
            tier1_out.append((prio, pkg))
        elif pkg.tier == 2 and experimental_search:
            tier2_out.append((prio, pkg))

    avail_ascs: dict[str, tuple[ClassInfo, AscendancyInfo]] = {}
    for cls, asc, _ in archetypes:
        if asc.name not in avail_ascs:
            avail_ascs[asc.name] = (cls, asc)

    igniter_spells = [
        g for g in sg.producers_by_mech.get("ignite", ())
        if "spell" in set(g.tags) and not g.from_item and g.spirit_cost == 0 and g.unlock_level <= tier_cfg.character_level
    ]
    igniter_spells.sort(key=lambda g: (float(g.cast_time or 1.0), g.name))

    # --- 4a. Skill-granting Supports ---
    for edge in edges:
        if edge.kind != "skill_granting_support":
            continue
        sup = game_data.support_gems_by_name.get(edge.source_name)
        if sup is None or sup.unlock_level > tier_cfg.character_level:
            continue
        if sup.is_lineage and (tier_cfg.is_ssf or not is_lineage_allowed_for_tier(tier_cfg.name, tier_cfg.character_level)):
            continue
        eff_tier = max(int(edge.tier), resolve_rules_tier(edge.rule_ids, registry))
        if eff_tier >= 3 or (eff_tier == 2 and not experimental_search):
            continue
        is_named_rule = all(not r.startswith("unregistered_") for r in edge.rule_ids)
        if eff_tier == 2 and not is_named_rule:
            continue

        sdesc = (sup.description or "").lower()
        is_curse_support = "curse" in set(sup.tags) or "supports curse skills" in sdesc
        consumes_ele_ail = "consume elemental ailments" in sdesc

        hosts: list[GemInfo] = []
        for sk_name, rows in sorted(by_skill.items()):
            hgem = rows[0][2]
            if hgem.unlock_level > tier_cfg.character_level or hgem.spirit_cost > 0 or hgem.from_item:
                continue
            if not game_data.can_support_gem(hgem, sup):
                continue
            if is_curse_support and "curse" not in set(hgem.tags):
                continue
            if consumes_ele_ail and ("spell" not in set(hgem.tags) or "curse" in set(hgem.tags)):
                continue
            hosts.append(hgem)

        if not hosts:
            continue

        # Curse area-burst supports (e.g. Doedre's Undoing): zero-delay boots + companion Doom Blast + Cascade
        if is_curse_support and "area" in sdesc and "curses" in sdesc:
            if tier_cfg.is_ssf or not tier_cfg.allow_uniques or not no_delay_uniques:
                continue
            if "after their curses are removed" in sdesc and any(s.name != sup.name for s, _ in verified_curse_grant_sups):
                continue
            enabler_unique = min(
                no_delay_uniques,
                key=lambda u: (float(economy.price_of_unique(u, default_divines=3.0)), u),
            )
            hosts.sort(key=lambda g: ("chaos" not in set(g.tags), g.name))
            for hgem in hosts[:2]:
                seed_sups: list[GemInfo] = [sup]
                rids = list(edge.rule_ids)
                for comp_sup, comp_rid in verified_curse_grant_sups:
                    if comp_sup.name == sup.name:
                        continue
                    if game_data.can_support_gem(hgem, comp_sup) and tier_cfg.support_slots >= 3:
                        casc = next(
                            (s for _, s in support_buckets["cascade"] if game_data.can_support_gem(hgem, s)),
                            None,
                        )
                        if casc is not None:
                            seed_sups.extend([comp_sup, casc])
                            rids.append(comp_rid)
                            break
                full_sups = _pick_non_conflicting_supports(
                    game_data,
                    hgem,
                    support_buckets["chaos_dot"] + support_buckets["damage"] + support_buckets["cast_speed"] + support_buckets["crit"],
                    limit=tier_cfg.support_slots,
                    seed_supports=seed_sups,
                    exclude_names_low=frozenset({"overabundance i", "overabundance ii"}) if len(seed_sups) >= 3 else frozenset(),
                )
                if len(full_sups) < tier_cfg.support_slots:
                    compat_fill = [
                        (1.0, s)
                        for s in game_data.get_compatible_supports(
                            hgem,
                            max_level=tier_cfg.character_level,
                            limit=30,
                            allow_lineage=(not tier_cfg.is_ssf and is_lineage_allowed_for_tier(tier_cfg.name, tier_cfg.character_level)),
                        )
                        if not s.is_lineage and "overabundance" not in s.name.lower()
                    ]
                    full_sups = _pick_non_conflicting_supports(
                        game_data,
                        hgem,
                        compat_fill,
                        limit=tier_cfg.support_slots,
                        seed_supports=full_sups,
                    )
                ranked_ascs = _rank_archetype_ascs(
                    game_data,
                    by_skill[hgem.name],
                    affinity_cache,
                    bonus_keywords=("curse", "chaos", "spell", "cast speed", "area"),
                )
                asc_limit = 4 if hgem.name.lower() == "despair" else 2
                for a_idx, (asc_score, _, asc, _) in enumerate(ranked_ascs[:asc_limit]):
                    req_notable = _asc_spell_leech_notable(game_data, asc.name)
                    pkg = _build_package(
                        family="skill_granting_core",
                        label=f"{asc.name} {hgem.name} + {sup.name} ({edge.bridge_name})",
                        ascendancy_name=asc.name,
                        main_skill=hgem.name,
                        weapon_family=_weapon_type_for_skill(hgem, game_data),
                        offense_profile="hit_crit",
                        defense_profile=_defense_profile_for_gem(hgem, asc.name),
                        locked_uniques=(enabler_unique,),
                        required_ascendancy_notable=req_notable,
                        locked_supports=[s.name for s in full_sups],
                        rule_ids=rids,
                        tier=resolve_rules_tier(rids, registry),
                    )
                    _emit(32.0 + asc_score * 0.35 - a_idx * 1.5, pkg)
            continue

        # Ailment-consuming spell-granting supports (e.g. Elemental Discharge -> Tier 2)
        if consumes_ele_ail:
            if one_button or not igniter_spells:
                continue
            hosts.sort(key=lambda g: (float(g.cast_time or 1.0), "projectile" not in set(g.tags), g.name))
            for hgem in hosts[:2]:
                igniter = next((ig for ig in igniter_spells if ig.name != hgem.name), None)
                if igniter is None:
                    continue
                full_sups = _pick_non_conflicting_supports(
                    game_data,
                    hgem,
                    support_buckets["damage"] + support_buckets["cast_speed"],
                    limit=min(3, tier_cfg.support_slots),
                    seed_supports=[sup],
                )
                ig_sups = _pick_non_conflicting_supports(
                    game_data,
                    igniter,
                    support_buckets["ignite"] + support_buckets["cast_speed"],
                    limit=2,
                )
                ranked_ascs = _rank_archetype_ascs(
                    game_data,
                    by_skill[hgem.name],
                    affinity_cache,
                    bonus_keywords=("elemental", "ignite", "fire", "spell", "cast speed"),
                )
                if not ranked_ascs:
                    continue
                asc_score, _, asc, _ = ranked_ascs[0]
                pkg = _build_package(
                    family="skill_granting_core",
                    label=f"{asc.name} {hgem.name} + {sup.name} + {igniter.name}",
                    ascendancy_name=asc.name,
                    main_skill=hgem.name,
                    weapon_family=_weapon_type_for_skill(hgem, game_data),
                    offense_profile="hit_crit",
                    defense_profile=_defense_profile_for_gem(hgem, asc.name),
                    locked_supports=[s.name for s in full_sups],
                    partner_skill=igniter.name,
                    locked_partner_supports=[s.name for s in ig_sups],
                    rule_ids=edge.rule_ids,
                    tier=eff_tier,
                )
                _emit(24.0 + asc_score * 0.3, pkg)

    # --- 4b. Skill-granting Ascendancy Notables ---
    for edge in edges:
        if edge.kind != "skill_granting_ascendancy":
            continue
        meta = edge.metadata or {}
        asc_name = str(meta.get("ascendancy_name") or "").strip()
        notable_name = edge.source_name
        grant_gem = game_data.gems_by_name.get(edge.bridge_name)
        if not asc_name or grant_gem is None or asc_name not in by_asc:
            continue
        eff_tier = max(int(edge.tier), resolve_rules_tier(edge.rule_ids, registry))
        if eff_tier >= 3 or (eff_tier == 2 and not experimental_search):
            continue

        grant_desc = (grant_gem.description or "").lower()
        asc_rows = by_asc[asc_name]

        # Case 1: Attack-hit Decay aura/herald notable (W1 emits explicit driver edges with exact rule IDs!)
        if meta.get("driver_role") == "decay" or "attack hits inflict decay" in grant_desc:
            if edge.target_kind != "skill":
                continue
            hgem = game_data.gems_by_name.get(edge.target_name)
            if hgem is None or hgem.unlock_level > tier_cfg.character_level or hgem.from_item:
                continue
            if not any(g.name == hgem.name for _, _, g in asc_rows):
                continue
            wfam = _weapon_type_for_skill(hgem, game_data)
            is_1h = wfam in ("Dagger", "Claw", "One Hand Sword", "One Hand Axe", "One Hand Mace", "Flail")
            decay_sup_pool = (
                support_buckets["attack_speed"]
                + support_buckets["chaos_dot"]
                + support_buckets["duration"]
                + support_buckets["damage"]
            )
            sups = _pick_non_conflicting_supports(
                game_data,
                hgem,
                decay_sup_pool,
                limit=min(3, tier_cfg.support_slots),
                exclude_names_low=frozenset({"brutality i", "brutality ii", "brutality iii", "pure brutality"}),
            )
            pkg = _build_package(
                family="skill_granting_core",
                label=f"{asc_name} {hgem.name} + {notable_name} ({grant_gem.name})",
                ascendancy_name=asc_name,
                main_skill=hgem.name,
                weapon_family=wfam,
                dual_wield=is_1h,
                offense_profile="hit_crit",
                defense_profile=_defense_profile_for_gem(hgem, asc_name),
                required_ascendancy_notable=notable_name,
                locked_supports=[s.name for s in sups],
                rule_ids=edge.rule_ids,
                tier=eff_tier,
            )
            _emit(36.0 if eff_tier == 1 else 26.0, pkg)
            continue

        # Case 2: Hazard-triggered notable (e.g. Dart Traps -> dart_traps_on_hazards, verified Tier 1)
        if "triggered when your hazards" in grant_desc:
            hazards = [
                hgem for _, _, hgem in asc_rows
                if "hazard" in set(hgem.tags) and "attack" in set(hgem.tags) and hgem.unlock_level <= tier_cfg.character_level
            ]
            hazards.sort(key=lambda g: (-g.tier, g.name))
            for hgem in hazards[:2]:
                sups = _pick_non_conflicting_supports(
                    game_data, hgem, support_buckets["damage"] + support_buckets["attack_speed"],
                    limit=min(3, tier_cfg.support_slots),
                )
                pkg = _build_package(
                    family="skill_granting_core",
                    label=f"{asc_name} {hgem.name} + {notable_name} ({grant_gem.name})",
                    ascendancy_name=asc_name,
                    main_skill=hgem.name,
                    weapon_family=_weapon_type_for_skill(hgem, game_data),
                    offense_profile="hit_crit",
                    defense_profile=_defense_profile_for_gem(hgem, asc_name),
                    required_ascendancy_notable=notable_name,
                    locked_supports=[s.name for s in sups],
                    rule_ids=edge.rule_ids,
                    tier=eff_tier,
                )
                _emit(28.0 if eff_tier == 1 else 16.0, pkg)
            continue

    # --- 4c. Skill-granting Uniques (e.g. Benevolence -> Tear Through Reality, Tier 2 while unverified!) ---
    for edge in edges:
        if edge.kind != "skill_granting_item":
            continue
        meta = edge.metadata or {}
        if not meta.get("is_item_main_skill"):
            continue
        eff_tier = max(int(edge.tier), resolve_rules_tier(edge.rule_ids, registry))
        if eff_tier >= 3 or (eff_tier == 2 and not experimental_search):
            continue
        if tier_cfg.is_ssf or not tier_cfg.allow_uniques or tier_cfg.max_uniques < 1:
            continue
        uname = edge.source_name
        if uname not in game_data.uniques_by_name:
            continue
        if float(economy.price_of_unique(uname, default_divines=3.0)) > tier_cfg.max_divines + 1e-9:
            continue
        grant_gem = game_data.gems_by_name.get(edge.bridge_name)
        if grant_gem is None:
            continue

        if grant_gem.name in by_skill:
            cand_rows = by_skill[grant_gem.name]
        else:
            cand_rows = [(cls, asc, grant_gem) for cls, asc in avail_ascs.values()]
        ranked_ascs = _rank_archetype_ascs(game_data, cand_rows, affinity_cache)
        if not ranked_ascs:
            continue
        asc_score, _, asc, _ = ranked_ascs[0]
        base_nm = str(meta.get("unique_base") or meta.get("base") or "")
        wfam = _infer_unique_weapon_class(game_data, base_nm) or _weapon_type_for_skill(grant_gem, game_data)
        sups = _pick_non_conflicting_supports(
            game_data,
            grant_gem,
            support_buckets["damage"] + support_buckets["attack_speed"] + support_buckets["crit"],
            limit=min(3, tier_cfg.support_slots),
        )
        pkg = _build_package(
            family="skill_granting_core",
            label=f"{asc.name} {grant_gem.name} ({uname})",
            ascendancy_name=asc.name,
            main_skill=grant_gem.name,
            weapon_family=wfam,
            dual_wield=wfam in ("Dagger", "Claw", "One Hand Sword", "One Hand Axe", "One Hand Mace"),
            offense_profile="hit_crit",
            defense_profile=_defense_profile_for_gem(grant_gem, asc.name),
            locked_uniques=(uname,),
            locked_supports=[s.name for s in sups],
            rule_ids=edge.rule_ids,
            tier=eff_tier,
        )
        _emit(25.0 + asc_score * 0.25, pkg)

    tier1_out.sort(key=lambda r: (-r[0], r[1].id))
    tier2_out.sort(key=lambda r: (-r[0], r[1].id))
    if not experimental_search:
        return tier1_out
    merged: list[tuple[float, Stage1Package]] = []
    for idx in range(max(len(tier1_out), len(tier2_out))):
        if idx < len(tier1_out):
            merged.append(tier1_out[idx])
        if idx < len(tier2_out):
            merged.append(tier2_out[idx])
    return merged


# ---------------------------------------------------------------------------
# Family 5: Universal Frenzy-Refill Core (Greentusk + Engage, Verified!)
# ---------------------------------------------------------------------------


def _generate_frenzy_refill_packages(
    game_data: GameData,
    by_skill: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]],
    economy: EconomySnapshot,
    tier_cfg: BudgetTier,
    registry: InteractionRegistry,
    db_path: Path | None,
    support_buckets: dict[str, list[tuple[float, GemInfo]]],
    affinity_cache: dict[tuple[str, str], float],
    *,
    one_button: bool,
    experimental_search: bool,
) -> list[tuple[float, Stage1Package]]:
    if one_button:
        return []
    if tier_cfg.is_ssf or not tier_cfg.allow_uniques or tier_cfg.max_uniques < 2:
        return []

    rule_id = "greentusk_pair_refill"
    rtier = resolve_rules_tier((rule_id,), registry)
    if rtier >= 3 or (rtier == 2 and not experimental_search):
        return []

    consumer_names: list[str] = _load_edges("frenzy_consumers", game_data, db_path, registry)
    if not consumer_names:
        return []

    out: list[tuple[float, Stage1Package]] = []
    seen_ids: set[str] = set()

    for cname in consumer_names:
        if cname not in by_skill:
            continue
        rows = by_skill[cname]
        cgem = rows[0][2]
        if cgem.unlock_level > tier_cfg.character_level or cgem.spirit_cost > 0 or cgem.from_item:
            continue
        ctags = set(cgem.tags)
        if "attack" not in ctags or ctags & {"buff", "aura", "meta", "warcry", "mark"}:
            continue

        producers = charge_discovery.charge_producers(game_data, cgem)
        if not producers:
            continue
        chosen_pair: tuple[GemInfo, str] | None = None
        for pname in producers:
            pgem = game_data.active_gems_by_name.get(pname)
            if pgem is None or pgem.unlock_level > tier_cfg.character_level:
                continue
            for uname in charge_discovery.hand_candidates(game_data, pgem):
                price_pair = 2.0 * float(economy.price_of_unique(uname, default_divines=3.0))
                if price_pair <= tier_cfg.max_divines + 1e-9:
                    chosen_pair = (pgem, uname)
                    break
            if chosen_pair is not None:
                break
        if chosen_pair is None:
            continue
        pgem, uname = chosen_pair

        is_mandatory = charge_cycle.needs_frenzy(game_data, cgem)
        is_all_spender = charge_cycle.may_spend_frenzy(game_data, cgem)
        is_single = charge_cycle.takes_one_charge(cgem)

        main_off_prof = "elemental_hit" if (ctags & {"fire", "cold", "lightning"}) else "hit_crit"
        main_sups = _pick_non_conflicting_supports(
            game_data,
            cgem,
            support_buckets["damage"] + support_buckets["attack_speed"] + support_buckets["crit"],
            limit=min(3, tier_cfg.support_slots),
            exclude_skill_types=("SkillConsumesFrenzyChargesOnUse",),
            offense_profile=main_off_prof,
        )
        partner_sups = _pick_non_conflicting_supports(
            game_data,
            pgem,
            support_buckets["attack_speed"] + support_buckets["crit"],
            limit=2,
        )

        ranked_ascs = _rank_archetype_ascs(
            game_data,
            rows,
            affinity_cache,
            bonus_keywords=("frenzy", "sword", "bow", "spear", "attack", "accuracy", "critical"),
        )
        if not ranked_ascs:
            continue

        wfam = _weapon_type_for_skill(cgem, game_data)
        max_ascs = 2 if (is_mandatory or is_all_spender) else 1
        for a_idx, (asc_score, _, asc, _) in enumerate(ranked_ascs[:max_ascs]):
            off_prof = "elemental_hit" if (ctags & {"fire", "cold", "lightning"}) else "hit_crit"
            pkg = _build_package(
                family="frenzy_refill_core",
                label=f"{asc.name} {cgem.name} + {uname} Pair ({pgem.name})",
                ascendancy_name=asc.name,
                main_skill=cgem.name,
                weapon_family=wfam,
                offense_profile=off_prof,
                defense_profile=_defense_profile_for_gem(cgem, asc.name),
                locked_uniques=(uname,),
                locked_supports=[s.name for s in main_sups],
                partner_skill=pgem.name,
                locked_partner_supports=[s.name for s in partner_sups],
                rule_ids=(rule_id,),
                tier=rtier,
            )
            if pkg.id in seen_ids:
                continue
            seen_ids.add(pkg.id)
            kind_bonus = 10.0 if is_mandatory else (8.0 if is_all_spender else (5.0 if is_single else 2.0))
            prio = (20.0 if rtier == 1 else 5.0) + kind_bonus + asc_score * 0.35 - a_idx * 1.5
            out.append((prio, pkg))

    out.sort(key=lambda r: (-r[0], r[1].id))
    return out


# ---------------------------------------------------------------------------
# Family 6: Companion Co-DPS Core (Spirit-Budgeted Tamed Companion)
# ---------------------------------------------------------------------------


def _generate_companion_codps_packages(
    game_data: GameData,
    by_asc: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]],
    tier_cfg: BudgetTier,
    support_buckets: dict[str, list[tuple[float, GemInfo]]],
    affinity_cache: dict[tuple[str, str], float],
) -> list[tuple[float, Stage1Package]]:
    """Discover Spirit-budgeted persistent Companion co-DPS packages purely from tree.json & gems.json."""
    asc_granted_names = {sname for (_, sname) in extract_ascendancy_granted_skills(game_data)}
    companion_cands = [
        g for g in game_data.active_gems
        if not g.from_item
        and g.name not in asc_granted_names
        and not g.weapon_types
        and "{" not in g.name
        and ":" not in g.name
        and g.unlock_level <= tier_cfg.character_level
        and {"companion", "minion", "persistent"} <= set(g.tags)
        and not (set(g.tags) & {"meta", "buff", "pack", "duration"})
    ]
    if not companion_cands:
        return []
    companion_gem = sorted(
        companion_cands,
        key=lambda g: ("beast companion" not in (g.description or "").lower(), "reviving" not in (g.description or "").lower(), g.name),
    )[0]

    comp_asc_notables: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for nd in game_data.nodes.values():
        asc_name = str(nd.get("ascendancyName") or "").strip()
        if not asc_name or asc_name not in by_asc or _is_zero_spirit_ascendancy(game_data, asc_name):
            continue
        n_name = str(nd.get("name") or "").strip()
        n_stats = " ".join(str(s) for s in (nd.get("stats") or []))
        if not n_name or not _COMPANION_TEXT_RE.search(f"{n_name} {n_stats}"):
            continue
        is_notable = bool(nd.get("isNotable") or nd.get("isMultipleChoiceOption"))
        n_low = n_stats.lower()
        n_score = (
            (5.0 if is_notable else 1.0)
            + (6.0 if "main hand weapon" in n_low or "added attack damage" in n_low else 0.0)
            + (2.5 if "increased damage" in n_low else 0.0)
            + (1.5 if "reservation efficiency" in n_low else 0.0)
            - (3.0 if "-4% to all elemental resistances" in n_low or "per non-idol" in n_low else 0.0)
        )
        comp_asc_notables[asc_name].append((n_score, n_name))

    if not comp_asc_notables:
        return []

    out: list[tuple[float, Stage1Package]] = []
    seen_ids: set[str] = set()

    for asc_name, notable_rows in sorted(comp_asc_notables.items()):
        notable_rows.sort(key=lambda r: (-r[0], r[1]))
        top_notable = notable_rows[0][1]
        asc_rows = by_asc[asc_name]

        skill_cands: list[tuple[float, ClassInfo, AscendancyInfo, GemInfo]] = []
        for cls, asc, gem in asc_rows:
            if gem.name == companion_gem.name or gem.from_item or gem.spirit_cost > 0:
                continue
            if gem.unlock_level > tier_cfg.character_level:
                continue
            gtags = set(gem.tags)
            if gtags & {"curse", "mark", "buff", "aura", "warcry", "travel", "movement", "totem"}:
                continue
            is_asc_companion = (
                "companion" in gtags
                and required_ascendancy_node_for_skill(game_data, asc_name, gem.name) is not None
            )
            if not is_asc_companion and "attack" not in gtags and "minion" not in gtags:
                continue
            akey = (asc_name, gem.name)
            aff = affinity_cache.get(akey)
            if aff is None:
                aff = compute_skill_ascendancy_affinity(gem, asc, cls, game_data)
                affinity_cache[akey] = aff
            if aff <= -50.0:
                continue
            sk_score = aff + (25.0 if is_asc_companion else 0.0) + (
                3.0 if "spear" in {w.lower() for w in (gem.weapon_types or ())} else 0.0
            )
            skill_cands.append((sk_score, cls, asc, gem))

        skill_cands.sort(key=lambda r: (-r[0], r[3].name))
        for idx, (sk_score, _, asc, gem) in enumerate(skill_cands[:4]):
            gtags = set(gem.tags)
            is_minion_main = "minion" in gtags and "attack" not in gtags
            off_prof = "minion_spirit" if is_minion_main else ("elemental_hit" if (gtags & {"fire", "cold", "lightning"}) else "hit_crit")
            sups = _pick_non_conflicting_supports(
                game_data,
                gem,
                support_buckets["damage"] + support_buckets["attack_speed"],
                limit=min(3, tier_cfg.support_slots),
                offense_profile=off_prof,
            )
            pkg = _build_package(
                family="companion_codps_core",
                label=f"{asc_name} {gem.name} + {companion_gem.name}",
                ascendancy_name=asc_name,
                main_skill=gem.name,
                weapon_family=_weapon_type_for_skill(gem, game_data),
                offense_profile=off_prof,
                defense_profile=_defense_profile_for_gem(gem, asc_name),
                required_ascendancy_notable=top_notable,
                locked_supports=[s.name for s in sups],
                locked_spirit_gems=(companion_gem.name,),
                rule_ids=(),
                tier=1,
            )
            if pkg.id in seen_ids:
                continue
            seen_ids.add(pkg.id)
            out.append((22.0 + sk_score * 0.25 - idx * 1.5, pkg))

    out.sort(key=lambda r: (-r[0], r[1].id))
    return out


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


def generate_stage1_packages(
    game_data: GameData,
    archetypes: Sequence[tuple[ClassInfo, AscendancyInfo, GemInfo]],
    economy: EconomySnapshot,
    budget_name: str,
    *,
    db_path: str | Path | None = None,
    one_button: bool = False,
    experimental_search: bool = False,
    max_per_arm: int = 3,
    max_total: int = 160,
    registry: InteractionRegistry | None = None,
) -> list[Stage1Package]:
    """Generate atomic, budget-checked, strictly registry-gated Stage-1 packages.

    All 6 families (`driver_energy_meta`, `conversion_ailment_chain`,
    `ailment_dot_core`, `skill_granting_core`, `frenzy_refill_core`,
    `companion_codps_core`) are synthesized purely from extracted PoE2 1.0 data
    with zero Lua calls and zero hardcoded build recipes.
    """
    if max_total <= 0 or max_per_arm <= 0 or not archetypes:
        return []

    tier_cfg = BUDGET_TIERS.get(budget_name, BUDGET_TIERS["league_start"])
    reg = registry if registry is not None else load_verified_interactions()
    resolved_db = _resolve_db_path(db_path)

    by_skill: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]] = defaultdict(list)
    by_asc: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]] = defaultdict(list)
    for cls, asc, gem in archetypes:
        by_skill[gem.name].append((cls, asc, gem))
        by_asc[asc.name].append((cls, asc, gem))

    support_buckets = _build_support_buckets(
        game_data,
        reg,
        max_level=tier_cfg.character_level,
    )
    affinity_cache: dict[tuple[str, str], float] = getattr(game_data, "_stage1_affinity_cache", None)
    if affinity_cache is None:
        affinity_cache = {}
        setattr(game_data, "_stage1_affinity_cache", affinity_cache)

    raw_by_family: dict[Stage1PackageFamily, list[tuple[float, Stage1Package]]] = {
        "driver_energy_meta": _generate_driver_energy_meta_packages(
            game_data, by_skill, tier_cfg, reg, resolved_db, support_buckets, affinity_cache,
            experimental_search=experimental_search,
        ),
        "conversion_ailment_chain": _generate_conversion_ailment_packages(
            game_data, by_skill, economy, tier_cfg, reg, resolved_db, support_buckets, affinity_cache,
            experimental_search=experimental_search,
        ),
        "ailment_dot_core": _generate_ailment_dot_packages(
            game_data, by_skill, tier_cfg, reg, support_buckets, affinity_cache,
            one_button=one_button, experimental_search=experimental_search,
        ),
        "skill_granting_core": _generate_skill_granting_packages(
            game_data, archetypes, by_skill, by_asc, economy, tier_cfg, reg, resolved_db,
            support_buckets, affinity_cache,
            one_button=one_button, experimental_search=experimental_search,
        ),
        "frenzy_refill_core": _generate_frenzy_refill_packages(
            game_data, by_skill, economy, tier_cfg, reg, resolved_db, support_buckets, affinity_cache,
            one_button=one_button, experimental_search=experimental_search,
        ),
        "companion_codps_core": _generate_companion_codps_packages(
            game_data, by_asc, tier_cfg, support_buckets, affinity_cache,
        ),
    }

    gated_by_family: dict[Stage1PackageFamily, list[Stage1Package]] = {}
    for fam in STAGE1_FAMILIES:
        kept: list[Stage1Package] = []
        for _, cand in raw_by_family[fam]:
            verified_pkg = _passes_gates(
                cand,
                game_data,
                economy,
                tier_cfg,
                reg,
                one_button=one_button,
                experimental_search=experimental_search,
            )
            if verified_pkg is not None:
                kept.append(verified_pkg)
        gated_by_family[fam] = kept

    # Family-balanced round-robin merge respecting `max_per_arm` and `max_total`
    selected: list[Stage1Package] = []
    seen_ids: set[str] = set()
    arm_counts: dict[tuple[str, str], int] = defaultdict(int)
    cursors: dict[Stage1PackageFamily, int] = {fam: 0 for fam in STAGE1_FAMILIES}

    while len(selected) < max_total:
        progressed = False
        for fam in STAGE1_FAMILIES:
            if len(selected) >= max_total:
                break
            pool = gated_by_family[fam]
            idx = cursors[fam]
            while idx < len(pool):
                pkg = pool[idx]
                idx += 1
                if pkg.id in seen_ids:
                    continue
                arm_key = (pkg.ascendancy_name, pkg.main_skill)
                if arm_counts[arm_key] >= max_per_arm:
                    continue
                selected.append(pkg)
                seen_ids.add(pkg.id)
                arm_counts[arm_key] += 1
                progressed = True
                break
            cursors[fam] = idx
        if not progressed:
            break

    return selected
