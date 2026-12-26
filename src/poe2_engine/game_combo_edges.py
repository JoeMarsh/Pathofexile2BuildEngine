"""Data-driven PoE2 mechanic-combo edge extraction from `game.sqlite` & `GameData`.

Extracts three families of mechanic chains with zero hardcoded build names or recipes:
1. Energy Meta chains (`ailment_crit_to_energy_meta`):
   Ailment/Crit driver -> Energy Meta host (`GeneratesEnergy` + `TriggersOtherSkill`) ->
   high-cast-time triggerable spell (`Triggerable` + `Spell` + `CastTime >= 900ms`).
2. Damage conversion & cross-ailment chains (`conversion_to_ailment_consumer`):
   Conversion / cross-ailment uniques & keystones -> compatible source-element skills &
   unlocked ailment / infusion / Energy-Meta consumers.
3. Skill-granting chains (`skill_granting_support`, `skill_granting_ascendancy`, `skill_granting_item`):
   - Skill-granting supports (`GemEffects.AdditionalGrantedEffects`, fallback to `GameData.support_gems`)
   - Skill-granting ascendancy notables (`GameData.nodes` `"Grants Skill: ..."` enriched via SQLite)
   - Skill-granting uniques (`GameData.uniques` `"Grants Skill: ..."` excluding base implicits, enriched via SQLite)

Plus `extract_frenzy_consumer_skills(...)` for universal charge-refill packages (`SkillConsumesFrenzyChargesOnUse`).

All edges pass through strict 3-tier registry gating (`verified_interactions.json` +
`mechanic_primitives.classify_interaction_tier`):
- Tier 1 (`verified` / native PoB2 stat conversion): eligible for official discovery & training.
- Tier 2 (`unverified_hypothesis` or unregistered skill-granting/Energy source): experimental-only
  (`include_experimental=True`), NEVER granted official credit.
- Tier 3 (`disproved`): hard-blocked EVERYWHERE, even when `include_experimental=True`.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
try:
    import sqlite3
except ImportError:  # Pyodide / WASM stdlib unvendors sqlite3
    sqlite3 = None  # type: ignore[assignment]
from typing import Any, Iterator, Literal

from poe2_engine import energy_trigger
from poe2_engine.data_extractor import GameData, GemInfo, _GRANTS_SKILL_RE
from poe2_engine.game_index import GameIndex, normalized
from poe2_engine.mechanic_primitives import (
    InteractionRegistry,
    classify_interaction_tier,
    default_game_sqlite_path,
    load_verified_interactions,
)
from poe2_engine.uniques import _active_unique_text

EdgeKind = Literal[
    "ailment_crit_to_energy_meta",
    "conversion_to_ailment_consumer",
    "skill_granting_support",
    "skill_granting_ascendancy",
    "skill_granting_item",
]

DbInput = Path | str | GameIndex | None

EXCLUDED_TRIGGER_PAYLOAD_SKILL_TYPES: frozenset[str] = frozenset({
    "Channel",
    "Meta",
    "Minion",
    "Totem",
    "Trap",
    "Curse",
    "Mark",
    "Aura",
    "Buff",
    "Warcry",
    "HasReservation",
    "Cooldown",
    "InbuiltTrigger",
})

_CONTEXT_SUFFIX_RE = re.compile(r"\s*\(<<support_context_[^>]+>>\)\s*$", re.IGNORECASE)
_DAMAGE_CONVERSION_RE = re.compile(
    r"(\d+)%\s+of\s+(?:(fire|cold|lightning|physical|chaos|elemental)\s+)?damage\s+converted\s+to\s+"
    r"(fire|cold|lightning|chaos)\s+damage",
    re.IGNORECASE,
)
_SPELL_CONVERSION_RE = re.compile(
    r"(fire|cold|lightning)\s+spells\s+convert\s+(\d+)%\s+of\s+(fire|cold|lightning)\s+damage\s+to\s+"
    r"(chaos|fire|cold|lightning)\s+damage",
    re.IGNORECASE,
)
_CROSS_AILMENT_RE = re.compile(
    r"\b(all|elemental|physical|fire|cold|lightning|chaos)\s+damage"
    r"(?:\s+from\s+hits|\s+with\s+this\s+weapon|\s+dealt\s+by\s+minions|\s+from\s+\w+\s+spells|\s+against\s+\w+\s+targets)*"
    r"(?:\s+also)?\s+contributes?\s+to\s+([^\n.;]+)",
    re.IGNORECASE,
)
_AILMENT_DEALS_INSTEAD_RE = re.compile(
    r"\b(ignite|bleeding)\s+(?:you\s+inflict|inflicted\s+with\s+[^\n.;]+?)\s+deals\s+"
    r"(chaos|fire|cold|lightning)\s+damage\s+instead",
    re.IGNORECASE,
)
_GRANT_FROM_DESC_RE = re.compile(
    r"\b(?:trigger|triggers|grants|granting)\s+([A-Z][A-Za-z' -]{2,36})\b"
)

_ELEMENT_NATIVE_AILMENTS: dict[str, tuple[str, ...]] = {
    "fire": ("ignite",),
    "cold": ("freeze", "chill"),
    "lightning": ("shock",),
    "chaos": ("poison",),
    "physical": ("bleeding",),
    "elemental": ("ignite", "freeze", "chill", "shock"),
}

_ELEMENT_EXPANSION: dict[str, tuple[str, ...]] = {
    "fire": ("fire",),
    "cold": ("cold",),
    "lightning": ("lightning",),
    "chaos": ("chaos",),
    "physical": ("physical",),
    "elemental": ("fire", "cold", "lightning"),
    "all": ("physical", "fire", "cold", "lightning", "chaos"),
}

_AILMENT_CONSUMER_SKILL_TYPE: dict[str, str] = {
    "freeze": "SkillConsumesFreeze",
    "shock": "SkillConsumesShock",
    "ignite": "SkillConsumesIgnite",
    "bleeding": "SkillConsumesBleeding",
    "poison": "SkillConsumesPoison",
}

_ELE_AILMENTS: frozenset[str] = frozenset({"ignite", "shock", "freeze", "chill", "electrocute"})


@dataclass(frozen=True)
class MechanicEdge:
    """Data-driven mechanic-combo edge extracted from `game.sqlite` and/or `GameData`."""

    kind: EdgeKind
    source_kind: str        # "skill" | "unique" | "keystone" | "support" | "ascendancy_notable"
    source_name: str
    bridge_name: str        # Meta gem name, conversion stat ID, or granted skill name
    target_kind: str        # "skill" | "ailment" | "infusion" | "support_host_type"
    target_name: str
    stat_ids: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    rule_ids: tuple[str, ...] = ()
    tier: int = 1

    @property
    def is_official(self) -> bool:
        return int(self.tier) == 1

    @property
    def is_experimental(self) -> bool:
        return int(self.tier) == 2

    @property
    def is_disproved(self) -> bool:
        return int(self.tier) == 3


# ---------------------------------------------------------------------------
# SQLite Connection & Path Resolution
# ---------------------------------------------------------------------------


def default_game_combo_db_path() -> Path | None:
    """Locate a local PoE2 `game.sqlite` / `game-*.sqlite` index if present (opt-in helper)."""
    base = default_game_sqlite_path()
    if base is not None and base.is_file():
        return base
    repo_root = Path(__file__).resolve().parents[2]
    search_dirs = [repo_root / "build" / "game-index"]
    for parent in repo_root.parents:
        candidate = parent / "build" / "game-index"
        if candidate not in search_dirs:
            search_dirs.append(candidate)
    for d in search_dirs:
        if not d.is_dir():
            continue
        matches = sorted(d.glob("game-*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
        if matches:
            return matches[0]
    return None


@contextmanager
def _open_sqlite_readonly(db_path: DbInput) -> Iterator[Any | None]:
    """Yield a read-only sqlite3 connection when `db_path` is provided and readable, else `None`."""
    if db_path is None or sqlite3 is None:
        yield None
        return
    if isinstance(db_path, GameIndex):
        yield db_path.db
        return
    path = Path(db_path)
    if not path.is_file():
        yield None
        return
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Strict 3-Tier Registry Gating
# ---------------------------------------------------------------------------


def _endpoint_exact_token_match(tokens: tuple[str, ...], candidate: str) -> bool:
    cand_low = (candidate or "").strip().lower()
    if not cand_low:
        return False
    return any(tok.strip().lower() == cand_low for tok in tokens)


def _match_support_rule_ids(
    support_name: str,
    granted_skill: str,
    registry: InteractionRegistry,
) -> tuple[str, ...]:
    """Match a skill-granting support edge against `verified_interactions.json`."""
    sup_low = support_name.strip().lower()
    grant_low = granted_skill.strip().lower()
    exact_hits: list[str] = []
    partial_hits: list[str] = []
    for rule in registry.interactions:
        if rule.producer.kind not in ("support", "skill"):
            continue
        prod_match = _endpoint_exact_token_match(rule.producer.tokens, sup_low)
        if not prod_match:
            continue
        if grant_low and _endpoint_exact_token_match(rule.consumer.tokens, grant_low):
            exact_hits.append(rule.id)
        elif rule.producer.kind == "support" and not exact_hits:
            partial_hits.append(rule.id)
    if exact_hits:
        return tuple(dict.fromkeys(exact_hits))
    if partial_hits:
        return tuple(dict.fromkeys(partial_hits))
    # Fallback to mechanic_primitives.classify_interaction_tier for skill-typed rules
    _tier, rule = classify_interaction_tier(support_name, granted_skill, registry)
    if rule is not None:
        return (rule.id,)
    return ()


def _match_energy_host_rule_ids(
    host_name: str,
    registry: InteractionRegistry,
) -> tuple[str, ...]:
    """Map Energy Meta hosts strictly to `verified_interactions.json` rules."""
    if host_name in energy_trigger.HOSTS:
        return (energy_trigger.RULE,)
    host_low = host_name.strip().lower()
    hits = [
        rule.id
        for rule in registry.interactions
        if rule.producer.kind == "skill" and _endpoint_exact_token_match(rule.producer.tokens, host_low)
    ]
    if hits:
        return tuple(dict.fromkeys(hits))
    return (f"unregistered_energy_meta_host:{normalized(host_name)}",)


def _match_ascendancy_grant_rule_ids(
    edge: MechanicEdge,
    registry: InteractionRegistry,
) -> tuple[str, ...]:
    """Match an ascendancy-granted skill edge to `verified_interactions.json`."""
    granted = edge.bridge_name.strip()
    notable = edge.source_name.strip()
    target = edge.target_name.strip()
    granted_low = granted.lower()
    target_low = target.lower()

    # Check if this granted skill has driver-specific grant rules (e.g., Herald of Chayula Decay)
    from poe2_engine.pob_optimizer import _GRANT_RULES

    if granted_low == "herald of chayula":
        role_rule = _GRANT_RULES.get((target, "decay"))
        if role_rule:
            return (role_rule,)
        for (driver_nm, role_nm), rid in _GRANT_RULES.items():
            if role_nm == "decay" and driver_nm.lower() == target_low:
                return (rid,)
        return ("unregistered_herald_of_chayula_decay_other_attack",)

    # Direct producer/consumer lookup via classify_interaction_tier when target is a concrete skill
    if target and edge.target_kind == "skill":
        _t, rule = classify_interaction_tier(granted, target, registry)
        if rule is not None:
            return (rule.id,)
        _t2, rule2 = classify_interaction_tier(target, granted, registry)
        if rule2 is not None:
            return (rule2.id,)

    # Exact endpoint token search on granted skill name or ascendancy notable name
    prod_hits: list[str] = []
    cons_hits: list[str] = []
    for rule in registry.interactions:
        if _endpoint_exact_token_match(rule.producer.tokens, granted) or (
            rule.producer.kind in ("passive", "ascendancy")
            and _endpoint_exact_token_match(rule.producer.tokens, notable)
        ):
            prod_hits.append(rule.id)
        elif rule.consumer.kind == "skill" and _endpoint_exact_token_match(rule.consumer.tokens, granted):
            cons_hits.append(rule.id)
    if prod_hits:
        # Prefer verified rule if multiple rules share the same producer (e.g. life_remnants_collection)
        verified_hits = [rid for rid in prod_hits if (r := registry.get(rid)) is not None and r.is_verified]
        return tuple(dict.fromkeys(verified_hits or prod_hits))
    if cons_hits:
        verified_hits = [rid for rid in cons_hits if (r := registry.get(rid)) is not None and r.is_verified]
        return tuple(dict.fromkeys(verified_hits or cons_hits))
    return (f"unregistered_skill_granting_ascendancy:{granted or notable}",)


def _match_item_grant_rule_ids(
    edge: MechanicEdge,
    registry: InteractionRegistry,
) -> tuple[str, ...]:
    """Match an item-granted skill edge to `verified_interactions.json` (defaults to `item_granted_main_skill`)."""
    item_name = edge.source_name.strip()
    granted = edge.bridge_name.strip()
    hits: list[str] = []
    for rule in registry.interactions:
        if rule.producer.kind in ("item", "unique") and _endpoint_exact_token_match(rule.producer.tokens, item_name):
            if not granted or _endpoint_exact_token_match(rule.consumer.tokens, granted):
                hits.append(rule.id)
    if hits:
        return tuple(dict.fromkeys(hits))
    # Check specific skill-producer rules that represent item-granted skills (e.g. Blazing Vortex, Flamewalker)
    for rule in registry.interactions:
        if rule.producer.kind == "skill" and _endpoint_exact_token_match(rule.producer.tokens, granted):
            # Never inherit a non-item verified rule (like Life Remnants from an ascendancy) onto an unverified item grant
            if not rule.is_verified:
                hits.append(rule.id)
    if hits:
        return tuple(dict.fromkeys(hits))
    return ("item_granted_main_skill",)


def _match_conversion_rule_ids(
    edge: MechanicEdge,
    registry: InteractionRegistry,
) -> tuple[str, ...]:
    """Attach governing registry rule IDs ONLY when a conversion edge feeds a registry-gated consumer."""
    found: list[str] = []
    if edge.target_kind == "infusion" or edge.metadata.get("requires_infusion"):
        found.append("infusion_remnant_supply_rates")
    if edge.target_kind == "skill":
        t_name = edge.target_name.strip()
        if t_name in energy_trigger.HOSTS:
            found.append(energy_trigger.RULE)
        elif t_name.lower() == "elemental discharge":
            found.append("elemental_discharge")
        else:
            # Check if consumer skill itself has a gating rule in verified_interactions.json
            for rule in registry.interactions:
                if rule.producer.kind == "skill" and _endpoint_exact_token_match(rule.producer.tokens, t_name):
                    # Consumer skills with explicit ailment-supply / prerequisite hypotheses
                    if rule.id in ("elemental_sundering_needs_ailments", "snap_ailment_supply", "ignited_ground_gas_explosion"):
                        found.append(rule.id)
                elif rule.consumer.kind == "skill" and _endpoint_exact_token_match(rule.consumer.tokens, t_name):
                    if rule.id in ("snap_ailment_supply", "ignited_ground_gas_explosion"):
                        found.append(rule.id)
            _t, rule = classify_interaction_tier(edge.source_name, t_name, registry)
            if rule is not None:
                found.append(rule.id)
    return tuple(dict.fromkeys(found))


def resolve_edge_tier(
    edge: MechanicEdge,
    registry: InteractionRegistry | None = None,
) -> tuple[int, tuple[str, ...]]:
    """Resolve `(tier, rule_ids)` for `edge` strictly via `verified_interactions.json`.

    - Tier 1 (`verified` or native PoB2 conversion with no unverified assumption)
    - Tier 2 (`unverified_hypothesis`, credit-blocked rule, or unregistered skill-granting / Energy source)
    - Tier 3 (`disproved` — always wins when any governing rule is disproved)
    """
    reg = registry if registry is not None else load_verified_interactions()

    if edge.rule_ids:
        rule_ids = tuple(dict.fromkeys(str(r) for r in edge.rule_ids if str(r).strip()))
    elif edge.kind == "ailment_crit_to_energy_meta":
        rule_ids = _match_energy_host_rule_ids(edge.bridge_name, reg)
    elif edge.kind == "conversion_to_ailment_consumer":
        rule_ids = _match_conversion_rule_ids(edge, reg)
    elif edge.kind == "skill_granting_support":
        matched = _match_support_rule_ids(edge.source_name, edge.bridge_name, reg)
        rule_ids = matched if matched else (f"unregistered_skill_granting_support:{edge.source_name}",)
    elif edge.kind == "skill_granting_ascendancy":
        rule_ids = _match_ascendancy_grant_rule_ids(edge, reg)
    elif edge.kind == "skill_granting_item":
        rule_ids = _match_item_grant_rule_ids(edge, reg)
    else:
        rule_ids = (f"unregistered_{edge.kind}:{edge.source_name}",)

    if not rule_ids:
        if edge.kind == "conversion_to_ailment_consumer":
            return 1, ()
        fallback_id = f"unregistered_{edge.kind}:{edge.source_name}"
        return 2, (fallback_id,)

    resolved_tiers: list[int] = []
    for rid in rule_ids:
        if rid.startswith("unregistered_"):
            resolved_tiers.append(2)
            continue
        r_tier, _rule = classify_interaction_tier(
            edge.source_name,
            edge.target_name or edge.bridge_name,
            reg,
            rule_id=rid,
        )
        resolved_tiers.append(int(r_tier))

    if any(t == 3 for t in resolved_tiers):
        return 3, rule_ids
    if any(t == 2 for t in resolved_tiers):
        return 2, rule_ids
    return 1, rule_ids


def _finalize_edge(edge: MechanicEdge, registry: InteractionRegistry) -> MechanicEdge:
    tier, rule_ids = resolve_edge_tier(edge, registry)
    return replace(edge, tier=tier, rule_ids=rule_ids)


# ---------------------------------------------------------------------------
# 1. Energy Meta Chains (`Ailment/Crit Driver -> Energy Meta -> Triggerable Spell`)
# ---------------------------------------------------------------------------


def _infer_host_trigger_condition(host_name: str, energy_stats: tuple[str, ...], gem: GemInfo | None) -> str:
    stats_blob = " ".join(energy_stats).lower()
    desc_blob = ((gem.description if gem else "") or "").lower()
    blob = f"{host_name.lower()} {stats_blob} {desc_blob}"
    if "on_crit" in stats_blob or "critical" in host_name.lower():
        return "crit"
    if (
        ("on_ignite" in stats_blob and "on_shock" in stats_blob)
        or "elemental ailment" in host_name.lower()
        or "elemental invocation" in host_name.lower()
    ):
        return "elemental_ailment"
    if "on_shock" in stats_blob or "cast on shock" in host_name.lower():
        return "shock"
    if "on_freeze" in stats_blob or "cast on freeze" in host_name.lower():
        return "freeze"
    if "on_ignite" in stats_blob or "cast on ignite" in host_name.lower():
        return "ignite"
    if "minion_death" in stats_blob or "minion" in host_name.lower():
        return "minion_death"
    if "melee_stun" in stats_blob or "stun" in host_name.lower():
        return "melee_stun"
    if "melee_kill" in stats_blob or "reaper" in host_name.lower():
        return "melee_kill"
    if "on_block" in stats_blob or "block" in host_name.lower():
        return "block"
    if "dodge" in blob:
        return "dodge"
    if "charm" in blob:
        return "charm"
    if "mana_spent" in stats_blob or "feral invocation" in host_name.lower():
        return "mana_spent"
    if "energy_shield_damage_taken" in stats_blob or "barrier" in host_name.lower():
        return "hit_taken"
    if "on_hit" in stats_blob or "on hit" in host_name.lower():
        return "hit"
    return "energy"


def _select_energy_drivers(
    game_data: GameData,
    trigger_cond: str,
    *,
    limit: int,
) -> list[GemInfo]:
    """Data-driven selection of compatible player-used drivers for an Energy Meta host."""
    from poe2_engine.optimizer import DEFAULT_SKILL_SEEDS, _is_meta_totem, _is_meta_trigger, is_viable_main_skill

    seed_low = {nm.lower() for names in DEFAULT_SKILL_SEEDS.values() for nm in names}
    scored: list[tuple[float, str, GemInfo]] = []

    for g in game_data.active_gems:
        if g.is_support or g.from_item or g.spirit_cost > 0 or g.tier <= 0:
            continue
        if not is_viable_main_skill(g) or _is_meta_trigger(g) or _is_meta_totem(g):
            continue
        tags = set(g.tags)
        if trigger_cond == "minion_death":
            if "minion" not in tags:
                continue
        else:
            if not energy_trigger.can_drive(g):
                continue
            if "minion" in tags:
                continue
        if game_data.gem_has_skill_type(g, "DegenOnlySpellDamage"):
            continue
        if g.cooldown > 1.5:
            continue

        if trigger_cond == "elemental_ailment":
            if not (tags & {"lightning", "cold", "fire"}):
                continue
        elif trigger_cond == "shock":
            if "lightning" not in tags:
                continue
        elif trigger_cond == "freeze":
            if "cold" not in tags:
                continue
        elif trigger_cond == "ignite":
            if "fire" not in tags:
                continue
        elif trigger_cond in ("melee_stun", "melee_kill"):
            if "melee" not in tags and "attack" not in tags:
                continue
        elif trigger_cond == "crit":
            if not (tags & {"spell", "attack"}):
                continue

        # Score purely from mechanical hit/cast cadence & tag alignment (zero hardcoded names)
        score = 0.0
        if "spell" in tags:
            score += 3.0 if trigger_cond in ("elemental_ailment", "crit", "shock", "freeze", "ignite") else 1.0
        if "projectile" in tags or "chaining" in tags:
            score += 2.0
        if "repeatable" in tags:
            score += 1.0
        if g.cast_time > 0.0:
            if g.cast_time <= 0.70:
                score += 2.5
            elif g.cast_time <= 0.95:
                score += 1.5
            elif g.cast_time >= 1.5:
                score -= 1.5
        if g.name.lower() in seed_low:
            score += 1.5
        if g.cooldown > 0.0:
            score -= 1.0
        scored.append((score, g.name, g))

    scored.sort(key=lambda row: (-row[0], row[1]))

    # Ensure elemental diversity (lightning / cold / fire / physical) across selected drivers
    picked: list[GemInfo] = []
    seen: set[str] = set()
    if trigger_cond in ("elemental_ailment", "crit", "hit"):
        for elem in ("lightning", "cold", "fire", "physical"):
            elem_cands = [g for _, _, g in scored if elem in g.tags and g.name not in seen]
            for g in elem_cands[: max(1, limit // 4)]:
                picked.append(g)
                seen.add(g.name)
    for _, _, g in scored:
        if len(picked) >= limit:
            break
        if g.name not in seen:
            picked.append(g)
            seen.add(g.name)
    return picked[:limit]


def extract_energy_meta_edges(
    game_data: GameData,
    db_path: DbInput = None,
    *,
    registry: InteractionRegistry | None = None,
    min_cast_time_ms: int = 900,
) -> list[MechanicEdge]:
    """Extract `ailment_crit_to_energy_meta` edges from `game.sqlite` (or `game_data` fallback)."""
    reg = registry if registry is not None else load_verified_interactions()
    hosts: list[dict[str, Any]] = []
    payloads: list[dict[str, Any]] = []
    backend = "game_data"

    with _open_sqlite_readonly(db_path) as conn:
        if conn is not None:
            backend = "sqlite"
            # Query 1a: Energy Meta Hosts
            host_rows = conn.execute(
                """
                SELECT sg.rid AS sg_rid, bit.label AS gem_name, ge.rid AS ge_rid,
                       json_extract(ge.data,'$.Id') AS effect_id,
                       json_extract(ge.data,'$.StatSet') AS stat_set_rid,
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
                ORDER BY bit.label
                """
            ).fetchall()
            seen_hosts: set[str] = set()
            for _sg_rid, gem_name, _ge_rid, eff_id, _ss_rid, energy_stats_csv in host_rows:
                h_name = str(gem_name or "").strip()
                if not h_name or h_name.lower() in seen_hosts:
                    continue
                e_stats = tuple(sorted(s.strip() for s in str(energy_stats_csv or "").split(",") if s.strip()))
                if "generic_ongoing_trigger_does_not_use_energy" in e_stats:
                    continue
                if "cast_on_death_gain_X_centienergy_on_death" in e_stats:
                    continue
                seen_hosts.add(h_name.lower())
                h_gem = game_data.gems_by_name.get(h_name)
                hosts.append({
                    "name": h_name,
                    "effect_id": str(eff_id or ""),
                    "energy_stats": e_stats,
                    "gem": h_gem,
                    "spirit_cost": int(h_gem.spirit_cost) if h_gem else 0,
                })

            # Query 1b: High-Cast-Time Triggerable Player Spells
            excl_sql = ",".join(f"'{t}'" for t in sorted(EXCLUDED_TRIGGER_PAYLOAD_SKILL_TYPES))
            payload_rows = conn.execute(
                f"""
                SELECT sg.rid, bit.label AS gem_name, json_extract(ge.data,'$.CastTime') AS cast_ms,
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
                  AND json_extract(ge.data,'$.CastTime') >= ?
                  AND a.rid IN (SELECT active_skill FROM skill_types WHERE type_id='Triggerable')
                  AND a.rid IN (SELECT active_skill FROM skill_types WHERE type_id='Spell')
                  AND a.rid NOT IN (SELECT active_skill FROM skill_types WHERE type_id IN ({excl_sql}))
                GROUP BY sg.rid, ge.rid
                ORDER BY cast_ms DESC, bit.label ASC
                """,
                (int(min_cast_time_ms),),
            ).fetchall()
            seen_payloads: set[str] = set()
            for _sg_rid, gem_name, cast_ms, stypes_csv in payload_rows:
                p_name = str(gem_name or "").strip()
                if not p_name or p_name.lower() in seen_payloads:
                    continue
                p_gem = game_data.gems_by_name.get(p_name)
                if p_gem is None:
                    continue
                seen_payloads.add(p_name.lower())
                stypes = tuple(sorted(s.strip() for s in str(stypes_csv or "").split(",") if s.strip()))
                payloads.append({
                    "name": p_name,
                    "cast_time_ms": int(cast_ms or 0),
                    "skill_types": stypes,
                    "gem": p_gem,
                    "pob_is_payload": energy_trigger.is_payload(game_data, p_gem),
                })

    if backend == "game_data":
        # Clean graceful fallback when db_path is None or unavailable
        seen_hosts_fb: set[str] = set()
        for g in [*game_data.active_gems, *game_data.spirit_gems]:
            if g.is_support or g.name.lower() in seen_hosts_fb:
                continue
            if not (
                game_data.gem_has_skill_type(g, "GeneratesEnergy")
                and game_data.gem_has_skill_type(g, "TriggersOtherSkill")
            ):
                continue
            if "meta" not in g.tags:
                continue
            seen_hosts_fb.add(g.name.lower())
            hosts.append({
                "name": g.name,
                "effect_id": g.granted_effect_id,
                "energy_stats": (),
                "gem": g,
                "spirit_cost": int(g.spirit_cost),
            })
        hosts.sort(key=lambda h: h["name"])

        id_to_st = {v: k for k, v in (game_data.skill_type_map or {}).items()}
        seen_payloads_fb: set[str] = set()
        for g in game_data.active_gems:
            if g.is_support or g.from_item or g.name.lower() in seen_payloads_fb:
                continue
            cast_ms = int(round(float(g.cast_time or 0.0) * 1000.0))
            if cast_ms < int(min_cast_time_ms):
                continue
            if not (game_data.gem_has_skill_type(g, "Triggerable") and game_data.gem_has_skill_type(g, "Spell")):
                continue
            if any(game_data.gem_has_skill_type(g, ex) for ex in EXCLUDED_TRIGGER_PAYLOAD_SKILL_TYPES):
                continue
            seen_payloads_fb.add(g.name.lower())
            stypes = tuple(sorted(id_to_st[t] for t in g.skill_types if t in id_to_st))
            payloads.append({
                "name": g.name,
                "cast_time_ms": cast_ms,
                "skill_types": stypes,
                "gem": g,
                "pob_is_payload": energy_trigger.is_payload(game_data, g),
            })
        payloads.sort(key=lambda p: (-int(p["cast_time_ms"]), p["name"]))

    # Order payloads: PoB-supported verified payloads first, then descending CastTime
    payloads.sort(key=lambda p: (0 if p["pob_is_payload"] else 1, -int(p["cast_time_ms"]), p["name"]))

    edges: list[MechanicEdge] = []
    seen_edge_keys: set[tuple[str, str, str]] = set()
    for host in hosts:
        h_name = host["name"]
        h_gem = host["gem"]
        e_stats = tuple(host["energy_stats"])
        trig_cond = _infer_host_trigger_condition(h_name, e_stats, h_gem)
        is_pob_host = h_name in energy_trigger.HOSTS

        host_payloads = payloads[:10] if is_pob_host else payloads[:3]
        host_drivers = _select_energy_drivers(game_data, trig_cond, limit=8 if is_pob_host else 2)

        for driver in host_drivers:
            for pl in host_payloads:
                if pl["name"].lower() == driver.name.lower():
                    continue
                ekey = (driver.name.lower(), h_name.lower(), pl["name"].lower())
                if ekey in seen_edge_keys:
                    continue
                seen_edge_keys.add(ekey)
                raw_edge = MechanicEdge(
                    kind="ailment_crit_to_energy_meta",
                    source_kind="skill",
                    source_name=driver.name,
                    bridge_name=h_name,
                    target_kind="skill",
                    target_name=pl["name"],
                    stat_ids=e_stats,
                    metadata={
                        "host_effect_id": host["effect_id"],
                        "host_spirit_cost": host["spirit_cost"],
                        "host_is_pob_supported": is_pob_host,
                        "payload_cast_time_ms": int(pl["cast_time_ms"]),
                        "payload_skill_types": tuple(pl["skill_types"]),
                        "payload_is_pob_supported": bool(pl["pob_is_payload"]),
                        "driver_tags": tuple(sorted(driver.tags)),
                        "driver_cast_time_ms": int(round(float(driver.cast_time or 0.0) * 1000.0)),
                        "trigger_condition": trig_cond,
                        "source_backend": backend,
                    },
                )
                edges.append(_finalize_edge(raw_edge, reg))
    return edges


# ---------------------------------------------------------------------------
# 2. Damage Conversion & Cross-Ailment Chains
# ---------------------------------------------------------------------------


def _parse_ailments_from_clause(clause: str) -> tuple[str, ...]:
    low = (clause or "").lower()
    # Ignore "instead of ..." tail so we extract only the UNLOCKED ailments, not replaced ones
    primary = low.split("instead of", 1)[0]
    found: list[str] = []
    for kw, canonical in (
        ("ignite", "ignite"),
        ("flammability", "ignite"),
        ("shock", "shock"),
        ("freeze", "freeze"),
        ("chill", "chill"),
        ("electrocute", "electrocute"),
        ("electrocution", "electrocute"),
        ("poison", "poison"),
        ("bleed", "bleeding"),
    ):
        if kw in primary and canonical not in found:
            found.append(canonical)
    return tuple(found)


def _sqlite_stat_semantic_keys(stat_name: str) -> list[tuple[str, str, str]]:
    """Parse a SQLite conversion/cross-ailment stat ID into `(op, src, dst)` keys for cross-joining."""
    s = stat_name.strip().lower()
    if s == "keystone_fire_spells_become_chaos_spells":
        return [("convert", "fire", "chaos")]
    if s == "base_ignite_deals_chaos_instead":
        return [("ailment_deals", "ignite", "chaos")]
    if s == "bleed_damage_applies_as_fire_instead_of_physical":
        return [("ailment_deals", "bleeding", "fire")]
    m = re.match(r"non_skill_base_([a-z]+)_damage_%_to_convert_to_([a-z]+)$", s)
    if m:
        return [("convert", m.group(1), m.group(2))]
    m = re.match(r"(?:local_|minion_)?([a-z]+)_damage_can_(?:inflict_)?(ignite|shock|chill|freeze|poison|bleeding)$", s)
    if m:
        return [("ailment", m.group(1), m.group(2))]
    if "contributes_to" in s:
        m_src = re.match(r"([a-z]+)_damage", s)
        src = m_src.group(1) if m_src else "all"
        hits = [("ailment", src, ail) for ail in ("ignite", "shock", "freeze", "chill", "poison", "bleeding") if ail in s]
        return hits
    return []


def _extract_conversion_effects_from_text(
    text: str,
    *,
    is_keystone: bool = False,
) -> list[dict[str, Any]]:
    """Parse structured damage conversion & cross-ailment clauses from active item/keystone text."""
    effects: list[dict[str, Any]] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        # Exclude purely defensive/taken-hit and resource-cost conversion lines
        if any(
            skip in low
            for skip in (
                "damage taken",
                "taken from hits",
                "inflicted on you",
                "on you",
                "mana cost",
                "mana costs",
                "life cost",
                "maximum life converted",
                "life leech",
                "parry physical damage",
                "energy shield",
            )
        ):
            continue

        # 1. Spell-specific conversion (e.g. Blackflame Covenant)
        for m in _SPELL_CONVERSION_RE.finditer(line):
            src = m.group(3).lower()
            dst = m.group(4).lower()
            pct = int(m.group(2))
            effects.append({
                "op": "convert",
                "src": src,
                "dst": dst,
                "pct": pct,
                "spell_only": True,
                "unlocked_ailments": _ELEMENT_NATIVE_AILMENTS.get(dst, ()),
                "line": line,
            })

        # 2. General damage conversion (e.g. Call of the Brotherhood, Original Sin, Blueflame, Avatar of Fire)
        for m in _DAMAGE_CONVERSION_RE.finditer(line):
            src = (m.group(2) or "all").lower()
            dst = m.group(3).lower()
            pct = int(m.group(1))
            if src == dst:
                continue
            effects.append({
                "op": "convert",
                "src": src,
                "dst": dst,
                "pct": pct,
                "spell_only": False,
                "unlocked_ailments": _ELEMENT_NATIVE_AILMENTS.get(dst, ()),
                "line": line,
            })

        # 3. Cross-ailment contribution (e.g. Three Dragons, Plaguefinger, Voltaxic Rift, Kitoko's Current)
        for m in _CROSS_AILMENT_RE.finditer(line):
            src = m.group(1).lower()
            spell_src_m = re.search(r"\bfrom\s+(fire|cold|lightning|chaos|physical)\s+spells\b", line, re.I)
            if spell_src_m:
                src = spell_src_m.group(1).lower()
            ails = _parse_ailments_from_clause(m.group(2))
            if not ails:
                continue
            effects.append({
                "op": "ailment",
                "src": src,
                "dst": ails[0],
                "pct": 100,
                "spell_only": bool(spell_src_m) or ("spells" in low and "attacks" not in low),
                "minion_only": "minions" in low,
                "unlocked_ailments": ails,
                "line": line,
            })

        # 4. Ailment damage-type shift (e.g. Blackflame / Blackflame Covenant / Blistering Bond)
        for m in _AILMENT_DEALS_INSTEAD_RE.finditer(line):
            ail = m.group(1).lower()
            dst = m.group(2).lower()
            src = "fire" if ail == "ignite" else "physical"
            effects.append({
                "op": "ailment_deals",
                "src": src,
                "dst": dst,
                "pct": 100,
                "spell_only": "fire spells" in low,
                "unlocked_ailments": (f"{dst}_{ail}", ail),
                "line": line,
            })

        # 5. Keystone-specific bleed/ailment transformation (e.g. Crimson Assault)
        if is_keystone and "bleeding you inflict" in low and not effects:
            effects.append({
                "op": "ailment",
                "src": "physical",
                "dst": "bleeding",
                "pct": 100,
                "spell_only": False,
                "unlocked_ailments": ("bleeding",),
                "line": line,
            })
    return effects


def _compatible_skills_for_source_elements(
    game_data: GameData,
    source_elements: tuple[str, ...],
    *,
    spell_only: bool = False,
    minion_only: bool = False,
    weapon_category: str = "",
    limit: int = 8,
) -> tuple[str, ...]:
    """Select compatible active skills matching conversion/cross-ailment source elements."""
    from poe2_engine.optimizer import DEFAULT_SKILL_SEEDS, _is_meta_totem, _is_meta_trigger, is_viable_main_skill

    seed_low = {nm.lower() for names in DEFAULT_SKILL_SEEDS.values() for nm in names}
    elem_set = set(source_elements)
    cat_low = (weapon_category or "").strip().lower()
    cat_to_weapon = {
        "bow": "Bow",
        "crossbow": "Crossbow",
        "spear": "Spear",
        "mace": "Mace",
        "sword": "Sword",
        "dagger": "Dagger",
        "claw": "Claw",
        "wand": "Wand",
        "staff": "Staff",
        "sceptre": "Sceptre",
        "quiver": "Bow",
    }
    req_weapon = cat_to_weapon.get(cat_low, "")

    scored: list[tuple[float, str]] = []
    for g in game_data.active_gems:
        if g.is_support or g.from_item or g.spirit_cost > 0 or g.tier <= 0:
            continue
        if not is_viable_main_skill(g) or _is_meta_trigger(g) or _is_meta_totem(g):
            continue
        if game_data.gem_has_skill_type(g, "TargetsDestructibleCorpses"):
            continue
        tags = set(g.tags)
        if minion_only and "minion" not in tags:
            continue
        if not minion_only and "minion" in tags:
            continue
        if spell_only and "spell" not in tags:
            continue
        if req_weapon:
            if req_weapon in ("Wand", "Staff"):
                if "spell" not in tags:
                    continue
            elif req_weapon == "Sceptre":
                if "minion" not in tags and "spell" not in tags:
                    continue
            else:
                if not any(req_weapon.lower() in wt.lower() for wt in g.weapon_types):
                    continue
        if not (tags & elem_set):
            continue
        sc = 2.0 if g.name.lower() in seed_low else 0.0
        if "spell" in tags or "attack" in tags:
            sc += 1.0
        if tags & {"projectile", "area", "strike", "slam", "chaining"}:
            sc += 1.0
        if "detonator" in tags or "hazard" in tags:
            sc -= 0.5
        scored.append((sc, g.name))

    scored.sort(key=lambda r: (-r[0], r[1]))
    return tuple(name for _, name in scored[:limit])


def extract_conversion_ailment_edges(
    game_data: GameData,
    db_path: DbInput = None,
    *,
    registry: InteractionRegistry | None = None,
) -> list[MechanicEdge]:
    """Extract `conversion_to_ailment_consumer` edges from `game.sqlite` + `GameData`."""
    reg = registry if registry is not None else load_verified_interactions()
    backend = "game_data"

    # SQLite stat vocabulary: semantic_key -> set[stat_id], plus keystone_gid -> set[stat_id]
    stat_vocab: dict[tuple[str, str, str], set[str]] = {}
    keystone_stats_by_gid: dict[int, set[str]] = {}
    ailment_consumers_sqlite: dict[str, list[str]] = {}
    infusion_consumers_sqlite: list[str] = []

    with _open_sqlite_readonly(db_path) as conn:
        if conn is not None:
            backend = "sqlite"
            # Query 2a: Keystones & Unique Mods with conversion / cross-ailment stat IDs
            rows = conn.execute(
                """
                SELECT f.owner, f.owner_id, r.label, json_extract(r.data,'$.Id') AS internal_id,
                       json_extract(r.data,'$.PassiveSkillGraphId') AS graph_id,
                       s.name AS stat_id, f.low, f.high
                FROM facts f
                JOIN stats s ON s.rid = f.stat
                JOIN records r ON r.source = f.owner AND r.rid = f.owner_id
                WHERE ((f.owner = 'PassiveSkills' AND json_extract(r.data,'$.IsKeystone') = 1)
                   OR (f.owner = 'Mods' AND json_extract(r.data,'$.Id') LIKE 'Unique%'))
                  AND (
                      s.name LIKE 'non_skill_base_%_to_convert_to_%'
                      OR s.name LIKE 'keystone_fire_spells_become_chaos_spells'
                      OR s.name LIKE 'keystone_avatar_of_fire'
                      OR s.name LIKE 'keystone_crimson_assault'
                      OR s.name LIKE '%_damage_can_ignite'
                      OR s.name LIKE '%_damage_can_shock'
                      OR s.name LIKE '%_damage_can_chill'
                      OR s.name LIKE '%_damage_can_freeze'
                      OR s.name LIKE '%_damage_can_poison'
                      OR s.name LIKE '%_damage_can_inflict_bleeding'
                      OR s.name LIKE 'base_ignite_deals_chaos_instead'
                      OR s.name LIKE 'bleed_damage_applies_as_%_instead%'
                      OR s.name LIKE '%_contributes_to_%'
                  )
                """
            ).fetchall()
            for owner, _oid, _label, _iid, gid, stat_id, _low, _high in rows:
                sid = str(stat_id or "").strip()
                if not sid:
                    continue
                if owner == "PassiveSkills" and gid is not None:
                    keystone_stats_by_gid.setdefault(int(gid), set()).add(sid)
                for skey in _sqlite_stat_semantic_keys(sid):
                    stat_vocab.setdefault(skey, set()).add(sid)

            # Active skills consuming ailments or infusions from SQLite skill_types
            c_rows = conn.execute(
                """
                SELECT DISTINCT bit.label AS gem_name, st.type_id
                FROM records sg
                JOIN records bit ON bit.source='BaseItemTypes' AND bit.rid = json_extract(sg.data,'$.BaseItemType')
                JOIN records gme ON gme.source='GemEffects' AND gme.rid = json_extract(sg.data,'$.GemEffects[0]')
                JOIN records ge ON ge.source='GrantedEffects' AND ge.rid = json_extract(gme.data,'$.GrantedEffect')
                JOIN records a ON a.source='ActiveSkills' AND a.rid = json_extract(ge.data,'$.ActiveSkill')
                JOIN skill_types st ON st.active_skill = a.rid
                WHERE sg.source='SkillGems'
                  AND bit.label NOT LIKE '[DNT%'
                  AND json_extract(ge.data,'$.IsSupport') = 0
                  AND st.type_id IN (
                      'SkillConsumesFreeze','SkillConsumesShock','SkillConsumesIgnite',
                      'SkillConsumesBleeding','SkillConsumesPoison','ConsumesInfusion'
                  )
                ORDER BY bit.label
                """
            ).fetchall()
            for gem_name, stype in c_rows:
                nm = str(gem_name or "").strip()
                g_obj = game_data.gems_by_name.get(nm) if nm else None
                if g_obj is None or g_obj.is_support or g_obj.from_item or g_obj.tier <= 0:
                    continue
                if stype == "ConsumesInfusion":
                    infusion_consumers_sqlite.append(g_obj.name)
                else:
                    ailment_consumers_sqlite.setdefault(str(stype), []).append(g_obj.name)

    # Resolve ailment/infusion consumers from SQLite or game_data fallback
    ailment_consumers: dict[str, tuple[str, ...]] = {}
    for ail, stype in _AILMENT_CONSUMER_SKILL_TYPE.items():
        if ailment_consumers_sqlite.get(stype):
            ailment_consumers[ail] = tuple(dict.fromkeys(ailment_consumers_sqlite[stype]))
        else:
            ailment_consumers[ail] = tuple(
                sorted(
                    g.name
                    for g in game_data.active_gems
                    if not g.is_support and not g.from_item and g.tier > 0 and game_data.gem_has_skill_type(g, stype)
                )
            )
    infusion_consumers = tuple(
        dict.fromkeys(
            infusion_consumers_sqlite
            or sorted(
                g.name
                for g in game_data.active_gems
                if not g.is_support and not g.from_item and g.tier > 0 and game_data.gem_has_skill_type(g, "ConsumesInfusion")
            )
        )
    )

    # Collect enablers from Keystones + Uniques
    enablers: list[dict[str, Any]] = []
    for nid, nd in sorted(game_data.nodes.items()):
        if not nd.get("isKeystone"):
            continue
        kname = str(nd.get("name", "")).strip()
        if not kname:
            continue
        st_text = "\n".join(str(s) for s in (nd.get("stats") or ()))
        effs = _extract_conversion_effects_from_text(st_text, is_keystone=True)
        if not effs:
            continue
        enablers.append({
            "source_kind": "keystone",
            "source_name": kname,
            "node_id": int(nid),
            "category": "",
            "effects": effs,
            "extra_stats": sorted(keystone_stats_by_gid.get(int(nid), set())),
        })

    for u in game_data.uniques:
        cat = str(u.get("category", "")).strip().lower()
        if cat in ("flask", "charm", "jewel"):
            continue
        uname = str(u.get("name", "")).strip()
        raw = str(u.get("raw", "") or "")
        if not uname or not raw:
            continue
        active_txt = _active_unique_text(raw)
        effs = _extract_conversion_effects_from_text(active_txt, is_keystone=False)
        if not effs:
            continue
        enablers.append({
            "source_kind": "unique",
            "source_name": uname,
            "node_id": None,
            "category": cat,
            "effects": effs,
            "extra_stats": [],
        })

    edges: list[MechanicEdge] = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    has_coea = "Cast on Elemental Ailment" in game_data.gems_by_name

    for en in enablers:
        src_kind = en["source_kind"]
        src_name = en["source_name"]
        cat = en["category"]
        node_id = en["node_id"]

        for eff in en["effects"]:
            op = eff["op"]
            src_elem = eff["src"]
            dst_elem = eff["dst"]
            src_elems = _ELEMENT_EXPANSION.get(src_elem, (src_elem,))
            unlocked_ails = tuple(eff["unlocked_ailments"])
            spell_only = bool(eff.get("spell_only", False))
            minion_only = bool(eff.get("minion_only", False))

            matched_stats: set[str] = set(en["extra_stats"])
            matched_stats.update(stat_vocab.get((op, src_elem, dst_elem), set()))
            for ail in unlocked_ails:
                matched_stats.update(stat_vocab.get(("ailment", src_elem, ail), set()))
                if op == "ailment_deals":
                    matched_stats.update(stat_vocab.get(("ailment_deals", ail, dst_elem), set()))
            stat_ids = tuple(sorted(matched_stats))

            compat_skills = _compatible_skills_for_source_elements(
                game_data,
                src_elems,
                spell_only=spell_only,
                minion_only=minion_only,
                weapon_category=cat,
                limit=8,
            )
            bridge = stat_ids[0] if stat_ids else f"{op}:{src_elem}->{dst_elem}"

            base_meta: dict[str, Any] = {
                "operation": op,
                "source_elements": src_elems,
                "target_element": dst_elem,
                "conversion_pct": int(eff.get("pct", 100)),
                "unlocked_ailments": unlocked_ails,
                "spell_only": spell_only,
                "minion_only": minion_only,
                "compatible_skills": compat_skills,
                "unique_category": cat,
                "keystone_node_id": node_id,
                "mod_line": eff["line"],
                "source_backend": backend,
            }

            # (a) Primary unlocked ailment / damage-type edge (Tier 1 native PoB2 conversion/ailment scaling)
            for ail in unlocked_ails:
                ekey = (src_kind, src_name.lower(), "ailment", ail)
                if ekey in seen_keys:
                    continue
                seen_keys.add(ekey)
                raw_edge = MechanicEdge(
                    kind="conversion_to_ailment_consumer",
                    source_kind=src_kind,
                    source_name=src_name,
                    bridge_name=bridge,
                    target_kind="ailment",
                    target_name=ail,
                    stat_ids=stat_ids,
                    metadata=dict(base_meta),
                )
                edges.append(_finalize_edge(raw_edge, reg))

            # (b) Unlocked Energy Meta consumer (`Cast on Elemental Ailment`) when elemental ailments unlocked
            if has_coea and not minion_only and (set(unlocked_ails) & _ELE_AILMENTS):
                ekey = (src_kind, src_name.lower(), "skill", "cast on elemental ailment")
                if ekey not in seen_keys:
                    seen_keys.add(ekey)
                    raw_edge = MechanicEdge(
                        kind="conversion_to_ailment_consumer",
                        source_kind=src_kind,
                        source_name=src_name,
                        bridge_name=bridge,
                        target_kind="skill",
                        target_name="Cast on Elemental Ailment",
                        stat_ids=stat_ids,
                        metadata=dict(base_meta),
                    )
                    edges.append(_finalize_edge(raw_edge, reg))

            # (c) Unlocked ailment-consuming skills (`SkillConsumesFreeze`/`Shock`/`Ignite`/`Bleeding`)
            for ail in unlocked_ails:
                for cons_skill in ailment_consumers.get(ail, ())[:3]:
                    ekey = (src_kind, src_name.lower(), "skill", cons_skill.lower())
                    if ekey in seen_keys:
                        continue
                    seen_keys.add(ekey)
                    raw_edge = MechanicEdge(
                        kind="conversion_to_ailment_consumer",
                        source_kind=src_kind,
                        source_name=src_name,
                        bridge_name=bridge,
                        target_kind="skill",
                        target_name=cons_skill,
                        stat_ids=stat_ids,
                        metadata={**base_meta, "consumed_ailment": ail},
                    )
                    edges.append(_finalize_edge(raw_edge, reg))

            # (d) Infusion consumer edge (gated by `infusion_remnant_supply_rates` -> Tier 2!)
            if op == "convert" and dst_elem in ("fire", "cold", "lightning") and infusion_consumers:
                ekey = (src_kind, src_name.lower(), "infusion", f"{dst_elem}_infusion")
                if ekey not in seen_keys:
                    seen_keys.add(ekey)
                    raw_edge = MechanicEdge(
                        kind="conversion_to_ailment_consumer",
                        source_kind=src_kind,
                        source_name=src_name,
                        bridge_name=bridge,
                        target_kind="infusion",
                        target_name=f"{dst_elem}_infusion",
                        stat_ids=stat_ids,
                        metadata={
                            **base_meta,
                            "requires_infusion": True,
                            "infusion_consumers": infusion_consumers[:6],
                        },
                    )
                    edges.append(_finalize_edge(raw_edge, reg))

    return edges


# ---------------------------------------------------------------------------
# 3. Skill-Granting Supports, Ascendancy Notables & Uniques
# ---------------------------------------------------------------------------


def _clean_granted_skill_name(raw_name: str) -> str:
    return _CONTEXT_SUFFIX_RE.sub("", (raw_name or "").strip()).strip()


def _format_host_type_summary(allowed_types: tuple[str, ...]) -> str:
    non_ops = [t for t in allowed_types if t not in ("AND", "OR", "NOT")]
    return "+".join(dict.fromkeys(non_ops[:3])) if non_ops else "Any"


def _compatible_host_skills_for_support(
    game_data: GameData,
    support_gem: GemInfo | None,
    *,
    limit: int = 12,
) -> tuple[str, ...]:
    if support_gem is None:
        return ()
    from poe2_engine.optimizer import DEFAULT_SKILL_SEEDS, _is_meta_totem, _is_meta_trigger

    seed_low = {nm.lower() for names in DEFAULT_SKILL_SEEDS.values() for nm in names}
    id_to_st = {v: k for k, v in (game_data.skill_type_map or {}).items()}
    req_names = {id_to_st[t] for t in support_gem.require_skill_types if t in id_to_st}
    targets_reservation = bool(req_names & {"HasReservation", "Aura", "Buff", "Meta"})
    scored: list[tuple[int, int, str]] = []
    for g in game_data.active_gems:
        if g.is_support or g.from_item or g.tier <= 0:
            continue
        if _is_meta_trigger(g) or _is_meta_totem(g):
            continue
        g_tags = set(g.tags)
        if not targets_reservation and (g.spirit_cost > 0 or (g_tags & {"meta", "aura", "persistent", "invocation"})):
            continue
        if game_data.can_support_gem(g, support_gem):
            # Prefer direct castable skills / damage curses over utility skills
            is_seed = 0 if g.name.lower() in seed_low else 1
            is_dmg_curse = 0 if ("curse" in g_tags and any(k in (g.description or "").lower() for k in ("resistance", "damage"))) else 1
            scored.append((is_seed, is_dmg_curse, g.name))
    scored.sort()
    return tuple(nm for _, _, nm in scored[:limit])


def _extract_skill_granting_supports(
    game_data: GameData,
    conn: Any | None,
    reg: InteractionRegistry,
) -> list[MechanicEdge]:
    edges: list[MechanicEdge] = []
    backend = "sqlite" if conn is not None else "game_data"

    if conn is not None:
        ast_map: dict[int, str] = {}
        for rid, ds in conn.execute("SELECT rid, data FROM records WHERE source='ActiveSkillType'"):
            try:
                sid = str(json.loads(ds).get("Id") or "")
                if sid:
                    ast_map[int(rid)] = sid
            except Exception:
                continue

        ge_map: dict[int, dict[str, Any]] = {}
        for rid, ds in conn.execute("SELECT rid, data FROM records WHERE source='GrantedEffects'"):
            try:
                ge_map[int(rid)] = json.loads(ds)
            except Exception:
                continue

        as_map: dict[int, dict[str, Any]] = {}
        for rid, ds in conn.execute("SELECT rid, data FROM records WHERE source='ActiveSkills'"):
            try:
                as_map[int(rid)] = json.loads(ds)
            except Exception:
                continue

        # Query 3a: Skill-granting supports via GemEffects.AdditionalGrantedEffects
        rows = conn.execute(
            """
            SELECT sg.rid, bit.label AS support_name, gme.label AS gem_effect_id,
                   json_extract(ge.data,'$.AllowedActiveSkillTypes') AS allowed_types_json,
                   json_extract(ge.data,'$.ExcludedActiveSkillTypes') AS excluded_types_json,
                   json_extract(ge.data,'$.AddedActiveSkillTypes') AS added_types_json,
                   json_extract(gme.data,'$.AdditionalGrantedEffects') AS granted_ge_ids_json
            FROM records sg
            JOIN records bit ON bit.source='BaseItemTypes' AND bit.rid = json_extract(sg.data,'$.BaseItemType')
            JOIN records gme ON gme.source='GemEffects' AND gme.rid = json_extract(sg.data,'$.GemEffects[0]')
            JOIN records ge ON ge.source='GrantedEffects' AND ge.rid = json_extract(gme.data,'$.GrantedEffect')
            WHERE sg.source='SkillGems'
              AND bit.label NOT LIKE '[DNT%'
              AND json_extract(ge.data,'$.IsSupport') = 1
              AND json_array_length(json_extract(gme.data,'$.AdditionalGrantedEffects')) > 0
            ORDER BY bit.label
            """
        ).fetchall()

        # Preload stat IDs for only the referenced granted effect stat sets
        needed_ss_rids: set[int] = set()
        parsed_rows: list[tuple[str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...], list[int]]] = []
        for _sg_rid, sup_name, gme_id, allowed_js, excluded_js, added_js, granted_js in rows:
            sname = str(sup_name or "").strip()
            if not sname:
                continue
            allowed_t = tuple(ast_map.get(int(x), str(x)) for x in (json.loads(allowed_js) or []))
            excluded_t = tuple(ast_map.get(int(x), str(x)) for x in (json.loads(excluded_js) or []))
            added_t = tuple(ast_map.get(int(x), str(x)) for x in (json.loads(added_js) or []))
            gids = [int(x) for x in (json.loads(granted_js) or [])]
            for gid in gids:
                ge_d = ge_map.get(gid) or {}
                ss = ge_d.get("StatSet")
                if ss is not None:
                    needed_ss_rids.add(int(ss))
            parsed_rows.append((sname, str(gme_id or ""), allowed_t, excluded_t, added_t, gids))

        ss_stats: dict[int, set[str]] = {}
        if needed_ss_rids:
            placeholders = ",".join("?" for _ in needed_ss_rids)
            for oid, sname in conn.execute(
                f"""
                SELECT f.owner_id, s.name
                FROM facts f
                JOIN stats s ON s.rid = f.stat
                WHERE f.owner = 'GrantedEffectStatSets' AND f.owner_id IN ({placeholders})
                """,
                tuple(sorted(needed_ss_rids)),
            ):
                ss_stats.setdefault(int(oid), set()).add(str(sname))

        grouped_support_grants: dict[tuple[str, str], dict[str, Any]] = {}
        for sname, gme_id, allowed_t, excluded_t, added_t, gids in parsed_rows:
            for gid in gids:
                ge_d = ge_map.get(gid) or {}
                ge_id = str(ge_d.get("Id") or "")
                as_rid = ge_d.get("ActiveSkill")
                as_d = as_map.get(int(as_rid), {}) if as_rid is not None else {}
                raw_disp = str(as_d.get("DisplayedName") or "").strip()
                if raw_disp.startswith("[DNT"):
                    continue
                cleaned = _clean_granted_skill_name(raw_disp) or ge_id
                if not cleaned:
                    continue
                key = (sname.lower(), cleaned.lower())
                bucket = grouped_support_grants.setdefault(
                    key,
                    {
                        "support_name": sname,
                        "granted_name": cleaned,
                        "gem_effect_id": gme_id,
                        "allowed_types": allowed_t,
                        "excluded_types": excluded_t,
                        "added_types": added_t,
                        "granted_effect_ids": [],
                        "cast_time_ms": int(ge_d.get("CastTime") or 0),
                        "stat_ids": set(),
                    },
                )
                if ge_id and ge_id not in bucket["granted_effect_ids"]:
                    bucket["granted_effect_ids"].append(ge_id)
                ss = ge_d.get("StatSet")
                if ss is not None:
                    bucket["stat_ids"].update(ss_stats.get(int(ss), set()))

        for bucket in grouped_support_grants.values():
            sname = bucket["support_name"]
            sup_gem = game_data.support_gems_by_name.get(sname)
            allowed_t = bucket["allowed_types"]
            raw_edge = MechanicEdge(
                kind="skill_granting_support",
                source_kind="support",
                source_name=sname,
                bridge_name=bucket["granted_name"],
                target_kind="support_host_type",
                target_name=_format_host_type_summary(allowed_t),
                stat_ids=tuple(sorted(bucket["stat_ids"]))[:24],
                metadata={
                    "gem_effect_id": bucket["gem_effect_id"],
                    "allowed_skill_types": allowed_t,
                    "excluded_skill_types": bucket["excluded_types"],
                    "added_skill_types": bucket["added_types"],
                    "granted_effect_ids": tuple(bucket["granted_effect_ids"]),
                    "granted_cast_time_ms": int(bucket["cast_time_ms"]),
                    "is_lineage": bool(sup_gem.is_lineage) if sup_gem else False,
                    "support_tier": int(sup_gem.tier) if sup_gem else 0,
                    "compatible_host_skills": _compatible_host_skills_for_support(game_data, sup_gem),
                    "source_backend": backend,
                },
            )
            edges.append(_finalize_edge(raw_edge, reg))
        return edges

    # Fallback (`db_path=None`): inspect game_data.support_gems (`gems.json`)
    id_to_st = {v: k for k, v in (game_data.skill_type_map or {}).items()}
    seen_fb: set[tuple[str, str]] = set()
    for sup in sorted(game_data.support_gems, key=lambda g: g.name):
        if not ("grants_active_skill" in sup.tags or sup.has_second_effect):
            continue
        desc = sup.description or ""
        if desc.lower().startswith("dnt"):
            continue
        granted_name = ""
        if sup.stat_sets:
            granted_name = _clean_granted_skill_name(str(sup.stat_sets[0].get("label") or ""))
        if not granted_name:
            m = _GRANT_FROM_DESC_RE.search(desc)
            if m:
                granted_name = m.group(1).strip()
        if not granted_name:
            granted_name = sup.name
        key = (sup.name.lower(), granted_name.lower())
        if key in seen_fb:
            continue
        seen_fb.add(key)
        allowed_t = tuple(id_to_st[t] for t in sup.require_skill_types if t in id_to_st)
        excluded_t = tuple(id_to_st[t] for t in sup.exclude_skill_types if t in id_to_st)
        added_t = tuple(sorted(id_to_st[t] for t in sup.add_skill_types if t in id_to_st))
        raw_edge = MechanicEdge(
            kind="skill_granting_support",
            source_kind="support",
            source_name=sup.name,
            bridge_name=granted_name,
            target_kind="support_host_type",
            target_name=_format_host_type_summary(allowed_t),
            stat_ids=(),
            metadata={
                "gem_effect_id": sup.granted_effect_id,
                "allowed_skill_types": allowed_t,
                "excluded_skill_types": excluded_t,
                "added_skill_types": added_t,
                "granted_effect_ids": (),
                "granted_cast_time_ms": int(round(float(sup.cast_time or 0.0) * 1000.0)),
                "is_lineage": bool(sup.is_lineage),
                "support_tier": int(sup.tier),
                "compatible_host_skills": _compatible_host_skills_for_support(game_data, sup),
                "source_backend": backend,
            },
        )
        edges.append(_finalize_edge(raw_edge, reg))
    return edges


def _sqlite_skill_enrichment(
    conn: Any | None,
    skill_names: set[str],
) -> dict[str, dict[str, Any]]:
    """Batch-enrich granted skill names with SQLite ActiveSkills, GrantedEffects, skill_types, and stat IDs."""
    if conn is None or not skill_names:
        return {}
    wanted_low = {s.strip().lower() for s in skill_names if s.strip()}
    if not wanted_low:
        return {}

    as_by_name: dict[str, tuple[int, str]] = {}
    for rid, ds in conn.execute("SELECT rid, data FROM records WHERE source='ActiveSkills'"):
        try:
            d = json.loads(ds)
        except Exception:
            continue
        disp = str(d.get("DisplayedName") or "").strip()
        if disp.lower() in wanted_low and disp.lower() not in as_by_name:
            as_by_name[disp.lower()] = (int(rid), str(d.get("Id") or ""))

    if not as_by_name:
        return {}

    as_rids = {v[0] for v in as_by_name.values()}
    as_to_ge: dict[int, tuple[int, str, int, int | None]] = {}
    for rid, ds in conn.execute("SELECT rid, data FROM records WHERE source='GrantedEffects'"):
        try:
            d = json.loads(ds)
        except Exception:
            continue
        ar = d.get("ActiveSkill")
        if ar is not None and int(ar) in as_rids:
            ar_i = int(ar)
            eff_id = str(d.get("Id") or "")
            # Prefer Player granted effect when multiple variants exist
            if ar_i not in as_to_ge or eff_id.endswith("Player"):
                as_to_ge[ar_i] = (
                    int(rid),
                    eff_id,
                    int(d.get("CastTime") or 0),
                    int(d["StatSet"]) if d.get("StatSet") is not None else None,
                )

    st_by_as: dict[int, set[str]] = {}
    ph_as = ",".join("?" for _ in as_rids)
    for ar, tid in conn.execute(
        f"SELECT active_skill, type_id FROM skill_types WHERE active_skill IN ({ph_as})",
        tuple(sorted(as_rids)),
    ):
        st_by_as.setdefault(int(ar), set()).add(str(tid))

    ss_rids = {v[3] for v in as_to_ge.values() if v[3] is not None}
    stats_by_ss: dict[int, set[str]] = {}
    if ss_rids:
        ph_ss = ",".join("?" for _ in ss_rids)
        for oid, sname in conn.execute(
            f"""
            SELECT f.owner_id, s.name
            FROM facts f
            JOIN stats s ON s.rid = f.stat
            WHERE f.owner = 'GrantedEffectStatSets' AND f.owner_id IN ({ph_ss})
            """,
            tuple(sorted(ss_rids)),
        ):
            stats_by_ss.setdefault(int(oid), set()).add(str(sname))

    out: dict[str, dict[str, Any]] = {}
    for nm_low, (ar, as_id) in as_by_name.items():
        ge_info = as_to_ge.get(ar)
        ss_rid = ge_info[3] if ge_info else None
        out[nm_low] = {
            "active_skill_id": as_id,
            "granted_effect_id": ge_info[1] if ge_info else "",
            "cast_time_ms": ge_info[2] if ge_info else 0,
            "skill_types": tuple(sorted(st_by_as.get(ar, set()))),
            "stat_ids": tuple(sorted(stats_by_ss.get(ss_rid, set())))[:24] if ss_rid is not None else (),
        }
    return out


def _extract_skill_granting_ascendancies(
    game_data: GameData,
    conn: Any | None,
    reg: InteractionRegistry,
) -> list[MechanicEdge]:
    backend = "sqlite" if conn is not None else "game_data"
    raw_grants: list[tuple[str, str, int, str]] = []
    seen_ng: set[tuple[str, str, str]] = set()

    for nid, nd in sorted(game_data.nodes.items()):
        asc_name = str(nd.get("ascendancyName") or "").strip()
        if not asc_name:
            continue
        notable_name = str(nd.get("name") or "").strip()
        if not notable_name:
            continue
        stat_blocks: list[str] = ["\n".join(str(s) for s in (nd.get("stats") or ()))]
        for opt in nd.get("variantOptions") or ():
            if isinstance(opt, dict):
                stat_blocks.append("\n".join(str(s) for s in (opt.get("stats") or ())))
        for blk in stat_blocks:
            for m in _GRANTS_SKILL_RE.finditer(blk):
                gname = m.group(1).strip()
                if not gname:
                    continue
                key = (asc_name.lower(), notable_name.lower(), gname.lower())
                if key in seen_ng:
                    continue
                seen_ng.add(key)
                raw_grants.append((asc_name, notable_name, int(nid), gname))

    enrich = _sqlite_skill_enrichment(conn, {g for _, _, _, g in raw_grants})
    from poe2_engine import granted_synergies
    from poe2_engine.pob_optimizer import _GRANT_RULES

    edges: list[MechanicEdge] = []
    for asc_name, notable_name, nid, granted_name in raw_grants:
        g_gem = game_data.gems_by_name.get(granted_name)
        canonical_granted = g_gem.name if g_gem is not None else granted_name
        info = enrich.get(canonical_granted.lower(), {})
        stat_ids = tuple(info.get("stat_ids", ()))
        base_meta = {
            "ascendancy_name": asc_name,
            "node_id": nid,
            "granted_effect_id": info.get("granted_effect_id") or (g_gem.granted_effect_id if g_gem else ""),
            "cast_time_ms": int(info.get("cast_time_ms") or (round(g_gem.cast_time * 1000) if g_gem else 0)),
            "skill_types": tuple(info.get("skill_types", ())),
            "granted_tags": tuple(sorted(g_gem.tags)) if g_gem else (),
            "source_backend": backend,
        }

        # Data-driven check: does this granted skill act as a Decay payoff driven by player attacks?
        # (e.g., Herald of the Dreamer -> Herald of Chayula: verified for Blade Vortex, Tier 2 for other attacks)
        is_decay_herald = bool(
            g_gem is not None and "attack hits inflict decay" in (g_gem.description or "").lower()
        )
        if is_decay_herald:
            # 1) Driver-specific rules declared in _GRANT_RULES (e.g. Blade Vortex -> Tier 1, Ethereal Knives -> Tier 2)
            emitted_drivers: set[str] = set()
            for (driver_name, role_name), _rid in sorted(_GRANT_RULES.items()):
                if role_name != "decay":
                    continue
                d_gem = game_data.gems_by_name.get(driver_name)
                if d_gem is None:
                    continue
                emitted_drivers.add(d_gem.name.lower())
                raw_edge = MechanicEdge(
                    kind="skill_granting_ascendancy",
                    source_kind="ascendancy_notable",
                    source_name=notable_name,
                    bridge_name=canonical_granted,
                    target_kind="skill",
                    target_name=d_gem.name,
                    stat_ids=stat_ids,
                    metadata={**base_meta, "driver_role": "decay"},
                )
                edges.append(_finalize_edge(raw_edge, reg))
            # 2) General non-Blade-Vortex attack host edge (Tier 2 `herald_of_chayula_decay_any_attack`)
            other_attacks = tuple(
                sorted(
                    g.name
                    for g in game_data.active_gems
                    if not g.is_support
                    and not g.from_item
                    and g.tier > 0
                    and g.name.lower() not in emitted_drivers
                    and granted_synergies._role(g, g_gem) == "decay"
                )[:8]
            )
            raw_gen = MechanicEdge(
                kind="skill_granting_ascendancy",
                source_kind="ascendancy_notable",
                source_name=notable_name,
                bridge_name=canonical_granted,
                target_kind="support_host_type",
                target_name="attack",
                stat_ids=stat_ids,
                metadata={**base_meta, "driver_role": "decay", "compatible_drivers": other_attacks},
            )
            edges.append(_finalize_edge(raw_gen, reg))
            continue

        # Data-driven hazard trigger driver lookup (e.g. Target: The Lord's Labyrinth -> Dart Traps)
        if g_gem is not None and "triggered when your hazards" in (g_gem.description or "").lower():
            hazard_drivers = tuple(
                sorted(
                    g.name
                    for g in game_data.active_gems
                    if not g.is_support
                    and not g.from_item
                    and g.tier > 0
                    and granted_synergies._role(g, g_gem) == "hazard trigger"
                )[:8]
            )
            if hazard_drivers:
                base_meta["compatible_drivers"] = hazard_drivers

        raw_edge = MechanicEdge(
            kind="skill_granting_ascendancy",
            source_kind="ascendancy_notable",
            source_name=notable_name,
            bridge_name=canonical_granted,
            target_kind="skill",
            target_name=canonical_granted,
            stat_ids=stat_ids,
            metadata=base_meta,
        )
        edges.append(_finalize_edge(raw_edge, reg))

    return edges


def _extract_skill_granting_uniques(
    game_data: GameData,
    conn: Any | None,
    reg: InteractionRegistry,
) -> list[MechanicEdge]:
    backend = "sqlite" if conn is not None else "game_data"

    # Build base-item implicit granted-skill filter purely from game_data.bases
    base_implicit_grants: dict[str, set[str]] = {}
    for b in game_data.bases:
        bnm = str(b.get("name", "")).strip().lower()
        imp = str(b.get("implicit", "") or "")
        if bnm and imp:
            ms = {m.group(1).strip().lower() for m in _GRANTS_SKILL_RE.finditer(imp)}
            if ms:
                base_implicit_grants[bnm] = ms

    raw_items: list[tuple[str, str, str, str]] = []
    seen_ug: set[tuple[str, str]] = set()
    for u in game_data.uniques:
        cat = str(u.get("category", "")).strip().lower()
        if cat in ("flask", "charm", "jewel"):
            continue
        uname = str(u.get("name", "")).strip()
        base_name = str(u.get("base", "")).strip()
        raw = str(u.get("raw", "") or "")
        if not uname or not raw:
            continue
        b_impl = base_implicit_grants.get(base_name.lower(), set())
        active_txt = _active_unique_text(raw)
        for m in _GRANTS_SKILL_RE.finditer(active_txt):
            gname = m.group(1).strip()
            if not gname or gname.lower() in b_impl:
                continue
            key = (uname.lower(), gname.lower())
            if key in seen_ug:
                continue
            seen_ug.add(key)
            raw_items.append((uname, cat, base_name, gname))

    # Match granted skill names case-insensitively to canonical GemInfo names
    gems_by_low = {nm.lower(): g for nm, g in game_data.gems_by_name.items()}
    canonical_names: set[str] = set()
    for _u, _c, _b, gname in raw_items:
        gm = gems_by_low.get(gname.lower())
        canonical_names.add(gm.name if gm else gname)

    enrich = _sqlite_skill_enrichment(conn, canonical_names)
    from poe2_engine import granted_synergies

    edges: list[MechanicEdge] = []
    for uname, cat, base_name, gname in raw_items:
        g_gem = gems_by_low.get(gname.lower())
        canonical = g_gem.name if g_gem is not None else gname.title()
        info = enrich.get(canonical.lower(), {})
        raw_edge = MechanicEdge(
            kind="skill_granting_item",
            source_kind="unique",
            source_name=uname,
            bridge_name=canonical,
            target_kind="skill",
            target_name=canonical,
            stat_ids=tuple(info.get("stat_ids", ())),
            metadata={
                "unique_category": cat,
                "unique_base": base_name,
                "is_item_main_skill": bool(g_gem is not None and granted_synergies.is_item_main_skill(g_gem)),
                "from_item": bool(g_gem.from_item) if g_gem else True,
                "granted_effect_id": info.get("granted_effect_id") or (g_gem.granted_effect_id if g_gem else ""),
                "cast_time_ms": int(info.get("cast_time_ms") or (round(g_gem.cast_time * 1000) if g_gem else 0)),
                "skill_types": tuple(info.get("skill_types", ())),
                "granted_tags": tuple(sorted(g_gem.tags)) if g_gem else (),
                "source_backend": backend,
            },
        )
        edges.append(_finalize_edge(raw_edge, reg))
    return edges


def extract_skill_granting_edges(
    game_data: GameData,
    db_path: DbInput = None,
    *,
    registry: InteractionRegistry | None = None,
) -> list[MechanicEdge]:
    """Extract all 3 skill-granting sources: supports, ascendancy notables, and uniques."""
    reg = registry if registry is not None else load_verified_interactions()
    with _open_sqlite_readonly(db_path) as conn:
        sup_edges = _extract_skill_granting_supports(game_data, conn, reg)
        asc_edges = _extract_skill_granting_ascendancies(game_data, conn, reg)
        item_edges = _extract_skill_granting_uniques(game_data, conn, reg)
    return [*sup_edges, *asc_edges, *item_edges]


# ---------------------------------------------------------------------------
# 4. Universal Frenzy Consumer Helper (for W3 Greentusk Packages)
# ---------------------------------------------------------------------------


def extract_frenzy_consumer_skills(
    game_data: GameData | None,
    db_path: DbInput = None,
) -> list[str]:
    """Return sorted active skill names with `SkillConsumesFrenzyChargesOnUse`."""
    with _open_sqlite_readonly(db_path) as conn:
        if conn is not None:
            rows = conn.execute(
                """
                SELECT DISTINCT bit.label AS gem_name
                FROM records sg
                JOIN records bit ON bit.source='BaseItemTypes' AND bit.rid = json_extract(sg.data,'$.BaseItemType')
                JOIN records gme ON gme.source='GemEffects' AND gme.rid = json_extract(sg.data,'$.GemEffects[0]')
                JOIN records ge ON ge.source='GrantedEffects' AND ge.rid = json_extract(gme.data,'$.GrantedEffect')
                JOIN records a ON a.source='ActiveSkills' AND a.rid = json_extract(ge.data,'$.ActiveSkill')
                WHERE sg.source='SkillGems'
                  AND bit.label NOT LIKE '[DNT%'
                  AND json_extract(ge.data,'$.IsSupport') = 0
                  AND a.rid IN (SELECT active_skill FROM skill_types WHERE type_id='SkillConsumesFrenzyChargesOnUse')
                ORDER BY bit.label
                """
            ).fetchall()
            names: list[str] = []
            seen: set[str] = set()
            for (gem_name,) in rows:
                nm = str(gem_name or "").strip()
                if not nm or nm.lower() in seen:
                    continue
                if game_data is not None and nm not in game_data.gems_by_name:
                    continue
                seen.add(nm.lower())
                names.append(nm)
            return sorted(names)

    if game_data is None:
        return []
    return sorted(
        {
            g.name
            for g in game_data.active_gems
            if not g.is_support and game_data.gem_has_skill_type(g, "SkillConsumesFrenzyChargesOnUse")
        }
    )


# ---------------------------------------------------------------------------
# 5. Unified Registry-Gated Aggregator
# ---------------------------------------------------------------------------


def extract_all_mechanic_edges(
    game_data: GameData,
    db_path: DbInput = None,
    *,
    include_experimental: bool = False,
    registry: InteractionRegistry | None = None,
) -> list[MechanicEdge]:
    """Extract all 3 mechanic-edge families with strict 3-tier registry gating.

    - Tier 3 (`disproved`): ALWAYS excluded (even when `include_experimental=True`).
    - Tier 2 (`unverified_hypothesis` / unregistered): included ONLY when `include_experimental=True`.
    - Tier 1 (`verified` / native PoB2 conversion): ALWAYS included.
    """
    reg = registry if registry is not None else load_verified_interactions()
    raw_edges = [
        *extract_energy_meta_edges(game_data, db_path=db_path, registry=reg),
        *extract_conversion_ailment_edges(game_data, db_path=db_path, registry=reg),
        *extract_skill_granting_edges(game_data, db_path=db_path, registry=reg),
    ]
    allowed_tiers = (1, 2) if include_experimental else (1,)
    out: list[MechanicEdge] = []
    for edge in raw_edges:
        tier, rule_ids = resolve_edge_tier(edge, reg)
        if tier == 3:
            continue
        if tier not in allowed_tiers:
            continue
        out.append(replace(edge, tier=tier, rule_ids=rule_ids))
    return out
