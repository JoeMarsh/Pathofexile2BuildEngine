"""Data-driven PoE2 1.0 mechanic primitive extraction & 3-tier interaction registry.

Extracts explicit, unambiguous mechanic primitives directly from `game.sqlite`
(exact stat IDs, `ActiveSkillType` flags, `GameConstants`, `GrantedEffects`,
`GrantedEffectStatSets`, `GrantedEffectsPerLevel`) with optional PoB2 Preview
cross-reference (`gems.json`, `tree.json`, `Uniques/*.lua`) for weapon types,
ascendancy notables, and unique item contracts.

Strict 3-tier confidence model (enforced via `verified_interactions.json`):
- Tier 1 (`verified`): Explicit `game.sqlite` stats/types + verified PoE2 1.0
  server behaviour. Normal training and exports may ONLY execute Tier 1 rules.
- Tier 2 (`unverified_hypothesis`): Client-hinted, server-unconfirmed. Strictly
  0 DPS credit in normal training & exports; surfaced only by
  `scripts/combo_hypotheses.py`.
- Tier 3 (`disproved` or unknown): Strictly ignored (0x credit everywhere).
"""

from __future__ import annotations

import json
import os
import re
try:
    import sqlite3
except ImportError:  # Pyodide / WASM stdlib unvendors sqlite3
    sqlite3 = None  # type: ignore[assignment]
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from poe2_engine.game_index import GameIndex, normalized

DEFAULT_INTERACTIONS_PATH = Path(__file__).with_name("verified_interactions.json")

_STATUS_TO_TIER: dict[str, int] = {
    "verified": 1,
    "unverified_hypothesis": 2,
    "disproved": 3,
}


# ---------------------------------------------------------------------------
# Path Resolution Helpers
# ---------------------------------------------------------------------------


def default_game_sqlite_path() -> Path | None:
    """Locate `game.sqlite` via `POE2_GAME_INDEX_DB` / `POE2_GAME_INDEX` or the local build index."""
    for var in ("POE2_GAME_INDEX_DB", "POE2_GAME_INDEX"):
        env_p = os.environ.get(var, "").strip()
        if env_p:
            p = Path(env_p)
            if p.is_file():
                return p
    repo_root = Path(__file__).resolve().parents[2]
    cand = repo_root / "build" / "game-index" / "game.sqlite"
    return cand if cand.is_file() else None


def default_gems_json_path() -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    cand = repo_root / "data" / "cache" / "gems.json"
    return cand if cand.is_file() else None


def default_tree_json_path() -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    cand = repo_root / "data" / "cache" / "tree.json"
    return cand if cand.is_file() else None


def default_uniques_dir() -> Path | None:
    pob_env = os.environ.get("POE2_POB_ROOT", "").strip()
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        Path(pob_env) / "src" / "Data" / "Uniques" if pob_env else None,
        repo_root / "vendor" / "PathOfBuilding-PoE2" / "src" / "Data" / "Uniques",
    ]
    for cand in candidates:
        if cand is not None and cand.is_dir():
            return cand
    return None


# ---------------------------------------------------------------------------
# 3-Tier Verified Interactions Registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InteractionEndpoint:
    kind: str  # "skill" | "tag" | "stat" | "primitive" | "unique" | "ascendancy"
    name: str  # Pipe-delimited exact tokens, e.g. "Frost Wall|Glacial Bolt"
    primitive: str = ""

    @property
    def tokens(self) -> tuple[str, ...]:
        return tuple(t.strip() for t in self.name.split("|") if t.strip())

    def matches(
        self,
        name: str,
        *,
        tags: set[str] | frozenset[str] = frozenset(),
        stats: set[str] | frozenset[str] = frozenset(),
        primitives: set[str] | frozenset[str] = frozenset(),
    ) -> int:
        """Return match specificity score (0 = no match, 1 = generic primitive/tag, 2 = exact stat, 3 = exact name)."""
        name_low = (name or "").strip().lower()
        tokens_low = {t.lower() for t in self.tokens}
        tags_low = {t.lower() for t in tags}
        stats_low = {s.lower() for s in stats}
        prims_low = {p.lower() for p in primitives}

        if self.kind in ("skill", "unique", "ascendancy"):
            if name_low and name_low in tokens_low:
                return 3
            return 0
        if self.kind == "stat":
            if stats_low & tokens_low:
                return 2
            return 0
        if self.kind == "tag":
            if name_low and name_low in tokens_low:
                return 3
            if tags_low & tokens_low:
                return 1
            return 0
        if self.kind == "primitive":
            if prims_low & tokens_low or (self.primitive and self.primitive.lower() in prims_low):
                return 1
            return 0
        return 0


@dataclass(frozen=True)
class PricingConstraints:
    interaction_mode: str = "shatter_burst"
    friendly_hit_allowed: bool = False
    shatter_all_at_once: bool = False
    destroy_on_single_hit: bool = False
    max_overlapping_explosions_per_target: int = 1
    counts_as_killing_blow: bool = False
    can_receive_debuff: bool = False
    requires_enemy_kill: bool = False
    default_segment_spacing_m: float = 0.9
    object_hp_stat: str = ""
    hit_limit_stat: str = ""
    shockwave_cd_ms_stat: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PricingConstraints":
        return cls(
            interaction_mode=str(data.get("interaction_mode", "shatter_burst")),
            friendly_hit_allowed=bool(data.get("friendly_hit_allowed", False)),
            shatter_all_at_once=bool(data.get("shatter_all_at_once", False)),
            destroy_on_single_hit=bool(data.get("destroy_on_single_hit", False)),
            max_overlapping_explosions_per_target=int(data.get("max_overlapping_explosions_per_target", 1) or 0),
            counts_as_killing_blow=bool(data.get("counts_as_killing_blow", False)),
            can_receive_debuff=bool(data.get("can_receive_debuff", False)),
            requires_enemy_kill=bool(data.get("requires_enemy_kill", False)),
            default_segment_spacing_m=float(data.get("default_segment_spacing_m", 0.9) or 0.9),
            object_hp_stat=str(data.get("object_hp_stat", "") or ""),
            hit_limit_stat=str(data.get("hit_limit_stat", "") or ""),
            shockwave_cd_ms_stat=str(data.get("shockwave_cd_ms_stat", "") or ""),
        )


PART_KINDS: tuple[str, ...] = ("fixed_value", "eligibility", "frequency", "benefit")
PART_STATES: tuple[str, ...] = ("supported", "unresolved", "excluded")


def _low_tuple(values: Any) -> tuple[str, ...]:
    return tuple(str(v).strip().lower() for v in (values or ()) if str(v).strip())


@dataclass(frozen=True)
class EligibilityRule:
    """Rule-local eligibility beyond endpoint matching.

    Endpoint tokens keep their OR meaning. These lists narrow one rule without
    changing that language. `requires` lists need every entry. `excludes` lists
    reject on any entry. A stat exclusion needs the acting skill's stat IDs. When
    the caller cannot supply them the rule is denied, never assumed clean.
    """

    consumer_requires_tags: tuple[str, ...] = ()
    consumer_excludes_tags: tuple[str, ...] = ()
    consumer_excludes_stats: tuple[str, ...] = ()
    producer_excludes_stats: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "EligibilityRule":
        data = data or {}
        unknown = set(data) - {f for f in cls.__dataclass_fields__}
        if unknown:
            raise ValueError(f"Unsupported eligibility keys: {sorted(unknown)}")
        return cls(**{k: _low_tuple(data.get(k)) for k in cls.__dataclass_fields__})

    @property
    def needs_consumer_stats(self) -> bool:
        return bool(self.consumer_excludes_stats)

    @property
    def needs_producer_stats(self) -> bool:
        return bool(self.producer_excludes_stats)


@dataclass(frozen=True)
class RulePart:
    """One separately evidenced part of a rule. Only `supported` can earn credit."""

    id: str
    kind: str
    state: str
    data: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def supported(self) -> bool:
        return self.state == "supported"


@dataclass(frozen=True)
class VerifiedInteraction:
    id: str
    status: str  # "verified" | "unverified_hypothesis" | "disproved"
    producer: InteractionEndpoint
    consumer: InteractionEndpoint
    summary: str
    pricing_constraints: PricingConstraints
    evidence: dict[str, Any] = field(default_factory=dict)
    verification_questions: tuple[str, ...] = ()
    # Audit metadata only. Never include it in tier resolution or pricing.
    coverage: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    eligibility: EligibilityRule = field(default_factory=EligibilityRule)
    parts: tuple[RulePart, ...] = ()
    # Evidence log: level, sources, who checked it, what would overturn it. Metadata, never read by pricing.
    validation: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    # Unmet scoring prerequisites found by strict validation. A blocked rule keeps its recorded status
    # but prices as an unverified hypothesis until its evidence is completed.
    credit_blockers: tuple[str, ...] = field(default=(), compare=False)

    def part(self, part_id: str) -> RulePart | None:
        return next((p for p in self.parts if p.id == part_id), None)

    def part_supported(self, part_id: str) -> bool:
        """True only for a declared, supported part of a verified rule."""
        part = self.part(part_id)
        return bool(self.is_verified and part is not None and part.supported)

    @property
    def tier(self) -> int:
        if self.status == "verified" and self.credit_blockers:
            return 2
        return _STATUS_TO_TIER.get(self.status, 3)

    @property
    def is_verified(self) -> bool:
        return self.status == "verified" and not self.credit_blockers

    @property
    def is_disproved(self) -> bool:
        return self.status == "disproved"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VerifiedInteraction":
        status = str(data.get("status", "disproved")).strip()
        if status not in _STATUS_TO_TIER:
            raise ValueError(f"Unsupported interaction status {status!r} for {data.get('id')!r}")
        prod = data.get("producer") or {}
        cons = data.get("consumer") or {}
        return cls(
            id=str(data["id"]),
            status=status,
            producer=InteractionEndpoint(
                kind=str(prod.get("kind", "skill")),
                name=str(prod.get("name", "")),
                primitive=str(prod.get("primitive", "")),
            ),
            consumer=InteractionEndpoint(
                kind=str(cons.get("kind", "skill")),
                name=str(cons.get("name", "")),
                primitive=str(cons.get("primitive", "")),
            ),
            summary=str(data.get("summary", "")),
            pricing_constraints=PricingConstraints.from_dict(data.get("pricing_constraints") or {}),
            evidence=dict(data.get("evidence") or {}),
            verification_questions=tuple(str(q) for q in (data.get("verification_questions") or ()) if str(q).strip()),
            coverage=dict(data.get("coverage") or {}),
            eligibility=EligibilityRule.from_dict(data.get("eligibility")),
            parts=_parse_parts(data.get("parts"), data.get("id")),
            validation=dict(data.get("validation") or {}),
        )


def _parse_parts(raw: Any, rule_id: Any) -> tuple[RulePart, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ValueError(f"parts must be an object for {rule_id!r}")
    out = []
    for pid, body in raw.items():
        if not isinstance(body, dict):
            raise ValueError(f"part {pid!r} of {rule_id!r} must be an object")
        kind, state = str(body.get("kind", "")), str(body.get("state", ""))
        if kind not in PART_KINDS or state not in PART_STATES:
            raise ValueError(f"part {pid!r} of {rule_id!r} has unsupported kind or state")
        out.append(RulePart(id=str(pid), kind=kind, state=state, data=dict(body)))
    return tuple(out)


def rule_eligibility(
    rule: "VerifiedInteraction",
    *,
    producer_tags: set[str] | frozenset[str] | tuple[str, ...] = (),
    consumer_tags: set[str] | frozenset[str] | tuple[str, ...] = (),
    producer_stats: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    consumer_stats: set[str] | frozenset[str] | tuple[str, ...] | None = None,
) -> tuple[bool, str]:
    """Apply a rule's local requirements and exclusions. Returns (eligible, reason).

    Pass `None` for stats that are unknown. An empty collection means the
    skill was resolved and carries none of them.
    """
    e = rule.eligibility
    c_tags = {str(t).lower() for t in consumer_tags}
    missing = [t for t in e.consumer_requires_tags if t not in c_tags]
    if missing:
        return False, "consumer_missing_required_tag:" + "|".join(missing)
    hit = [t for t in e.consumer_excludes_tags if t in c_tags]
    if hit:
        return False, "consumer_excluded_tag:" + "|".join(hit)
    for side, needed, stats in (
        ("consumer", e.consumer_excludes_stats, consumer_stats),
        ("producer", e.producer_excludes_stats, producer_stats),
    ):
        if not needed:
            continue
        if stats is None:
            return False, f"{side}_exclusion_stats_unavailable"
        low = {str(x).lower() for x in stats}
        hit = [x for x in needed if x in low]
        if hit:
            return False, f"{side}_excluded_stat:" + "|".join(hit)
    return True, ""


_SKILL_STATS_CACHE: dict[str, Any] = {}


def known_skill_stats(name: str) -> frozenset[str] | None:
    """Client stat IDs for a skill, or None when they cannot be trusted for eligibility.

    None covers a missing index, an unknown skill, and a skill whose requested level had no row
    (its values would come from another level). The result is the union over the skill's stat
    sets, so use it only for exclusions. `skill_stat_sets` keeps the sets apart.
    """
    if "index" not in _SKILL_STATS_CACHE:
        try:
            cat = extract_mechanic_primitives()
            _SKILL_STATS_CACHE["index"] = {
                k.strip().lower(): frozenset(v) for k, v in (cat.skill_stats_index or {}).items()
            }
            _SKILL_STATS_CACHE["sets"] = {
                k.strip().lower(): dict(v) for k, v in (cat.skill_stat_sets_index or {}).items()
            }
            _SKILL_STATS_CACHE["fallbacks"] = {
                k.strip().lower(): v for k, v in (cat.skill_level_fallbacks or {}).items()
            }
        except Exception:
            _SKILL_STATS_CACHE["index"] = None
    index = _SKILL_STATS_CACHE["index"]
    if index is None:
        return None
    key = (name or "").strip().lower()
    if key in _SKILL_STATS_CACHE.get("fallbacks", {}):
        return None
    return index.get(key)


def skill_stat_sets(name: str) -> dict[str, frozenset[str]] | None:
    """Stat IDs per stat set ("<effect id>:<row>") for a skill, or None under the same rules as above."""
    if known_skill_stats(name) is None:
        return None
    return dict(_SKILL_STATS_CACHE.get("sets", {}).get((name or "").strip().lower(), {}))


@dataclass(frozen=True)
class InteractionRegistry:
    schema_version: int
    game_patch: str
    interactions: tuple[VerifiedInteraction, ...]
    by_id: dict[str, VerifiedInteraction]

    def get(self, rule_id: str) -> VerifiedInteraction | None:
        return self.by_id.get(rule_id)

    def by_status(self, status: str) -> list[VerifiedInteraction]:
        return [it for it in self.interactions if it.status == status]

    def verified(self) -> list[VerifiedInteraction]:
        """Rules that may earn credit: recorded as verified and free of credit blockers."""
        return [it for it in self.interactions if it.is_verified]

    def credit_blocked(self) -> list[VerifiedInteraction]:
        return [it for it in self.interactions if it.credit_blockers]

    def hypotheses(self) -> list[VerifiedInteraction]:
        return self.by_status("unverified_hypothesis")

    def disproved(self) -> list[VerifiedInteraction]:
        return self.by_status("disproved")


_DEFAULT_REGISTRY_CACHE: InteractionRegistry | None = None


def load_verified_interactions(path: Path | str | None = None) -> InteractionRegistry:
    """Load `verified_interactions.json` into a validated `InteractionRegistry`."""
    global _DEFAULT_REGISTRY_CACHE
    resolved = Path(path) if path is not None else DEFAULT_INTERACTIONS_PATH
    if path is None and _DEFAULT_REGISTRY_CACHE is not None:
        return _DEFAULT_REGISTRY_CACHE
    raw = json.loads(resolved.read_text(encoding="utf-8"))
    from .registry_validation import validate

    found = validate(raw)
    if found.errors:
        raise ValueError(f"{resolved.name} failed strict validation: " + "; ".join(found.errors[:8])
                         + (f" (+{len(found.errors) - 8} more)" if len(found.errors) > 8 else ""))
    items = tuple(
        replace(VerifiedInteraction.from_dict(entry), credit_blockers=tuple(found.credit_blockers.get(entry["id"], ())))
        for entry in raw["interactions"]
    )
    by_id: dict[str, VerifiedInteraction] = {}
    for item in items:
        if item.id in by_id:
            raise ValueError(f"Duplicate verified_interactions.json id: {item.id!r}")
        by_id[item.id] = item
    reg = InteractionRegistry(
        schema_version=int(raw.get("schema_version", 1)),
        game_patch=str(raw.get("game_patch", "")),
        interactions=items,
        by_id=by_id,
    )
    if path is None:
        _DEFAULT_REGISTRY_CACHE = reg
    return reg


def classify_interaction_tier(
    producer: str,
    consumer: str,
    registry: InteractionRegistry | None = None,
    *,
    rule_id: str | None = None,
    producer_tags: set[str] | frozenset[str] = frozenset(),
    consumer_tags: set[str] | frozenset[str] = frozenset(),
    producer_stats: set[str] | frozenset[str] | None = None,
    consumer_stats: set[str] | frozenset[str] | None = None,
    producer_primitives: set[str] | frozenset[str] = frozenset(),
    consumer_primitives: set[str] | frozenset[str] = frozenset(),
    consumer_primitive_filter: str | None = None,
    rejected: list[tuple[VerifiedInteraction, str]] | None = None,
) -> tuple[int, VerifiedInteraction | None]:
    """Classify a `(producer, consumer)` interaction into Tier 1 / 2 / 3.

    - Tier 1: matched `verified` entry (executable in training & exports).
    - Tier 2: matched `unverified_hypothesis` entry (0 DPS in training; hypothesis CLI only).
    - Tier 3: matched `disproved` entry OR completely unknown (0x everywhere).
    """
    reg = registry if registry is not None else load_verified_interactions()
    if rule_id is not None:
        # Status lookup by ID. Pricing applies `rule_eligibility` separately.
        rule = reg.get(rule_id)
        if rule is None:
            return 3, None
        return rule.tier, rule

    def resolved(given: set[str] | frozenset[str] | None, needed: bool, name: str):
        if given is not None or not needed:
            return given
        return known_skill_stats(name)

    best_score: tuple[int, int, int] = (-1, -1, -1)
    best_rule: VerifiedInteraction | None = None
    for rule in reg.interactions:
        if consumer_primitive_filter and rule.consumer.primitive != consumer_primitive_filter:
            continue
        p_score = rule.producer.matches(
            producer, tags=producer_tags, stats=producer_stats or frozenset(), primitives=producer_primitives
        )
        if p_score <= 0:
            continue
        c_score = rule.consumer.matches(
            consumer, tags=consumer_tags, stats=consumer_stats or frozenset(), primitives=consumer_primitives
        )
        if c_score <= 0:
            if rejected is not None and p_score >= 3 and rule.eligibility != EligibilityRule():
                # Keep a reason when a named producer meets a consumer its rule rules out.
                _ok, reason = rule_eligibility(rule, producer_tags=producer_tags, consumer_tags=consumer_tags,
                                               producer_stats=(), consumer_stats=())
                rejected.append((rule, reason or "consumer_endpoint_mismatch"))
            continue
        # A pair the rule itself excludes is not an instance of the rule.
        eligible, reason = rule_eligibility(
            rule,
            producer_tags=producer_tags,
            consumer_tags=consumer_tags,
            producer_stats=resolved(producer_stats, rule.eligibility.needs_producer_stats, producer),
            consumer_stats=resolved(consumer_stats, rule.eligibility.needs_consumer_stats, consumer),
        )
        if not eligible:
            if rejected is not None:
                rejected.append((rule, reason))
            continue
        # Mode-specific disproved sub-claims (e.g. multi_segment_shotgun) must not
        # shadow an orthogonal verified interaction unless explicitly requested.
        # Ordinary rules flipped to "disproved" remain active so they block fallback to Tier 2.
        if (
            rule.is_disproved
            and rule.consumer.primitive == "multi_segment_shotgun"
            and consumer_primitive_filter is None
            and "multi_segment_shotgun" not in {p.lower() for p in consumer_primitives}
        ):
            continue
        # Prefer highest endpoint specificity, then verified > disproved > hypothesis on ties.
        status_rank = 3 if rule.is_verified else (2 if rule.is_disproved else 1)
        rank = (p_score + c_score, status_rank, -rule.tier)
        if rank > best_score:
            best_score = rank
            best_rule = rule

    if best_rule is None:
        return 3, None
    return best_rule.tier, best_rule


# ---------------------------------------------------------------------------
# Mechanic Primitive Dataclasses (Extracted Purely From Client Data)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DestructibleObjectSpec:
    """Explicit `spawns_destructible_object` primitive extracted from `game.sqlite`."""

    skill_name: str
    granted_effect_id: str
    object_kind: str  # ice_crystal | barricade_wall | bell_anvil | lightning_rod | spike | mirror | orb | vine_pod | shade
    max_active: int
    per_cast_count: int | None
    wall_length_m: float | None
    object_hp: float | None
    hit_limit: int | None
    shockwave_cd_s: float
    ailment_threshold: float | None
    blast_radius_m: float
    secondary_radius_m: float
    duration_s: float
    cast_time_s: float
    cooldown_s: float
    mana_cost: float
    expand_delay_s: float
    repeat_interval_s: float = 0.0
    required_combo: int = 0
    can_be_culled: bool = False
    always_primed_for_stun: bool = False
    always_crit_target: bool = False
    weapon_types: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    skill_types: tuple[str, ...] = ()
    stat_ids: tuple[str, ...] = ()
    source_note: str = ""
    # Automatic firing interval of the object itself, when the client states one.
    bolt_interval_s: float = 0.0


@dataclass(frozen=True)
class PayoffPrimitiveSpec:
    """Explicit `per_target_aoe_payoff`, `on_kill_explosion`, `consumes_debuff`, `chain_fork_split`, or `destroy_object_trigger`."""

    source_name: str
    source_kind: str  # "skill" | "support" | "ascendancy" | "unique"
    primitive_kind: str  # "per_target_aoe_payoff" | "on_kill_explosion" | "consumes_debuff" | "chain_fork_split" | "destroy_object_trigger"
    trigger_event: str  # "on_hit" | "on_kill" | "on_killing_blow" | "on_overkill" | "on_shatter" | "manual_detonate" | "on_chain" | "on_warcry" | "on_slam" | "on_cull" | "on_heavy_stun"
    debuff_or_state: str
    blast_radius_m: float = 0.0
    max_explosions: int | None = None
    prolif_depth: int = 0
    chain_count: int = 0
    forks: bool = False
    split_count: int = 0
    cast_time_s: float = 0.0
    cooldown_s: float = 0.0
    mana_cost: float = 0.0
    weapon_types: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    skill_types: tuple[str, ...] = ()
    stat_ids: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class StateEdge:
    """Explicit state producer/consumer edge from `ActiveSkillType` / `game.sqlite` stats."""

    source_name: str
    source_kind: str  # "skill" | "support" | "ascendancy" | "unique" | "keystone"
    role: str  # "producer" | "consumer"
    state: str
    evidence_key: str  # Exact SkillType or stat ID


@dataclass
class PrimitiveCatalog:
    """Complete catalog of explicit PoE2 1.0 mechanic primitives extracted from client data."""

    destructible_objects: dict[str, DestructibleObjectSpec] = field(default_factory=dict)
    payoffs: list[PayoffPrimitiveSpec] = field(default_factory=list)
    state_edges: list[StateEdge] = field(default_factory=list)
    game_constants: dict[str, float] = field(default_factory=dict)
    skill_stats_index: dict[str, set[str]] = field(default_factory=dict)
    skill_types_index: dict[str, set[str]] = field(default_factory=dict)
    skill_tags_index: dict[str, set[str]] = field(default_factory=dict)
    skill_weapons_index: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Stats per stat set, keyed "<effect id>:<stat set row>". `skill_stats_index` is their union per
    # display name and is only safe for exclusions, where any flagged set excludes the skill.
    skill_stat_sets_index: dict[str, dict[str, frozenset[str]]] = field(default_factory=dict)
    # Skills whose requested level had no row, as (requested, resolved). Their stats are not used
    # for eligibility because the values belong to a different level.
    skill_level_fallbacks: dict[str, tuple[int, int]] = field(default_factory=dict)
    requested_level: int = 20
    db_path: str = ""

    def payoffs_by_kind(self, primitive_kind: str) -> list[PayoffPrimitiveSpec]:
        return [p for p in self.payoffs if p.primitive_kind == primitive_kind]

    def producers_for(self, state: str) -> list[StateEdge]:
        return [e for e in self.state_edges if e.role == "producer" and e.state == state]

    def consumers_for(self, state: str) -> list[StateEdge]:
        return [e for e in self.state_edges if e.role == "consumer" and e.state == state]

    def summary_counts(self) -> dict[str, int]:
        return {
            "destructible_objects": len(self.destructible_objects),
            "payoffs": len(self.payoffs),
            "per_target_aoe_payoff": len(self.payoffs_by_kind("per_target_aoe_payoff")),
            "on_kill_explosion": len(self.payoffs_by_kind("on_kill_explosion")),
            "consumes_debuff": len(self.payoffs_by_kind("consumes_debuff")),
            "chain_fork_split": len(self.payoffs_by_kind("chain_fork_split")),
            "destroy_object_trigger": len(self.payoffs_by_kind("destroy_object_trigger")),
            "state_edges": len(self.state_edges),
            "game_constants": len(self.game_constants),
        }


# ---------------------------------------------------------------------------
# Stat-Driven Classification Maps (Zero Skill Names)
# ---------------------------------------------------------------------------

_DESTRUCTIBLE_MAX_ACTIVE_STATS: tuple[tuple[str, str], ...] = (
    ("base_number_of_shield_walls_allowed", "barricade_wall"),
    ("base_number_of_tempest_bells_allowed", "bell_anvil"),
    ("base_number_of_anvils_allowed", "bell_anvil"),
    ("spectral_bells_maximum_active_bells", "bell_anvil"),
    ("support_mini_bells_maximum_bells_allowed", "bell_anvil"),
    ("base_number_of_grim_pillars_allowed", "ice_crystal"),
    ("base_number_of_frozen_locus_allowed", "ice_crystal"),
    ("midnight_star_max_ice_crystals", "ice_crystal"),
    ("number_of_lightning_rods_allowed", "lightning_rod"),
    ("spike_slam_max_spikes", "spike"),
    ("base_mirror_of_refraction_limit", "mirror"),
    ("orb_of_storms_base_maximum_number_of_orbs", "orb"),
    ("solar_orb_base_maximum_number_of_orbs", "orb"),
    ("base_maximum_number_of_frost_bombs", "orb"),
    ("number_of_vine_arrow_pod_allowed", "vine_pod"),
)

_DESTRUCTIBLE_HP_STATS: tuple[str, ...] = (
    "frost_wall_maximum_life",
    "shield_wall_maximum_life",
    "skill_shade_base_maximum_life",
)

_DESTRUCTIBLE_HIT_LIMIT_STATS: tuple[str, ...] = (
    "bell_hit_limit",
    "anvil_hit_limit",
    "lightning_rod_number_of_chains_allowed",
    "orb_of_storms_maximum_number_of_hits",
)

_SKILLTYPE_STATE_MAP: dict[str, tuple[str, str]] = {
    # (role, canonical_state)
    "SkillConsumesFreeze": ("consumer", "freeze"),
    "SkillConsumesShock": ("consumer", "shock"),
    "SkillConsumesIgnite": ("consumer", "ignite"),
    "SkillConsumesBleeding": ("consumer", "bleeding"),
    "SkillConsumesPoison": ("consumer", "poison"),
    "SkillConsumesParried": ("consumer", "parried"),
    "SkillConsumesDazed": ("consumer", "dazed"),
    "ConsumesFullyBrokenArmour": ("consumer", "armour_break"),
    "ConsumesInfusion": ("consumer", "infusion"),
    "GeneratesInfusion": ("producer", "infusion"),
    "GeneratesRemnants": ("producer", "remnant"),
    "GeneratesCharges": ("producer", "charges"),
    "ConsumesCharges": ("consumer", "charges"),
    "RequiresCharges": ("consumer", "charges"),
    "SkillConsumesPowerChargesOnUse": ("consumer", "power_charge"),
    "SkillConsumesFrenzyChargesOnUse": ("consumer", "frenzy_charge"),
    "SkillConsumesEnduranceChargesOnUse": ("consumer", "endurance_charge"),
    "ConsumesRage": ("consumer", "rage"),
    "ConsumesCoating": ("consumer", "coating"),
    "TargetsDestructibleCorpses": ("consumer", "corpse"),
    "TargetsDestructibleRareCorpses": ("consumer", "rare_corpse"),
    "AppliesDecay": ("producer", "decay"),
    "AppliesParried": ("producer", "parried"),
    "ComboStacking": ("consumer", "combo"),
    "EntersReadiedStance": ("producer", "ready_stance"),
    "ReadiedSkill": ("consumer", "ready_stance"),
    "RequiresReadiedStance": ("consumer", "ready_stance"),
    "CreatesGasCloud": ("producer", "gas_cloud"),
    "Detonator": ("consumer", "detonatable"),
    "Hazard": ("producer", "hazard"),
    "ThrowsTrap": ("producer", "trap_hazard"),
    "CreatesFissure": ("producer", "fissure"),
    "CreatesBuriedBlades": ("producer", "buried_blade"),
    "CreatesSandDisk": ("producer", "sand_disk"),
    "CreatesShades": ("producer", "shade"),
    "IceCrystal": ("producer", "ice_crystal"),
    "Wall": ("producer", "wall"),
    "IsTempestBell": ("producer", "bell"),
    "Orb": ("producer", "orb"),
    "AppliesCurse": ("producer", "curse"),
    "Mark": ("producer", "mark"),
    "MinionsCanExplode": ("producer", "explodable_minion"),
}


def _stat_val(stats_map: dict[str, float | None], *keys: str) -> float | None:
    for k in keys:
        if k in stats_map and stats_map[k] is not None:
            return float(stats_map[k])  # type: ignore[arg-type]
    return None


def _load_gems_metadata(gems_json_path: Path | None) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[int, str]]:
    """Load optional PoB2 `gems.json` for `skillTypes`, `weaponTypes`, `tags`, and descriptions."""
    if gems_json_path is None or not gems_json_path.is_file():
        return {}, {}, {}
    raw = json.loads(gems_json_path.read_text(encoding="utf-8"))
    st_raw = raw.get("skillTypes") or {}
    id_to_st = (
        {int(v): str(k) for k, v in st_raw.items()}
        if isinstance(st_raw, dict)
        else {i + 1: str(k) for i, k in enumerate(st_raw)}
    )
    by_ge_id: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for section in ("active", "support"):
        for g in raw.get(section) or ():
            if not isinstance(g, dict):
                continue
            ge_id = str(g.get("grantedEffectId") or g.get("id") or "")
            if ge_id:
                by_ge_id[ge_id] = g
            nm = str(g.get("name") or "")
            if nm:
                by_name[nm.lower()] = g
    return by_ge_id, by_name, id_to_st


def _load_sqlite_active_skill_type_map(conn: sqlite3.Connection) -> dict[int, str]:
    """Load `ActiveSkillType` table from `game.sqlite` if Phase 1.1 has indexed it."""
    rows = conn.execute(
        "SELECT rid, data FROM records WHERE source='ActiveSkillType'"
    ).fetchall()
    out: dict[int, str] = {}
    for rid, ds in rows:
        try:
            d = json.loads(ds)
            sid = str(d.get("Id") or "")
            if sid:
                out[int(rid)] = sid
        except Exception:
            continue
    return out


def _extract_player_skills_from_sqlite(
    conn: sqlite3.Connection,
    level: int,
    gems_by_ge_id: dict[str, dict[str, Any]],
    gems_by_name: dict[str, dict[str, Any]],
    pob_st_map: dict[int, str],
) -> tuple[
    dict[str, DestructibleObjectSpec],
    list[PayoffPrimitiveSpec],
    list[StateEdge],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, tuple[str, ...]],
]:
    sqlite_ast_map = _load_sqlite_active_skill_type_map(conn)

    # Identify all player-accessible GrantedEffects: gem_aliases + Player/Unique/Ascendancy/Support IDs
    gem_alias_effects = {
        int(r[0]) for r in conn.execute("SELECT DISTINCT effect FROM gem_aliases").fetchall()
    }
    ge_rows = conn.execute("SELECT rid, label, data FROM records WHERE source='GrantedEffects'").fetchall()

    # Preload ActiveSkills lookup
    active_skills: dict[int, dict[str, Any]] = {}
    for rid, ds in conn.execute("SELECT rid, data FROM records WHERE source='ActiveSkills'").fetchall():
        active_skills[int(rid)] = json.loads(ds)

    destructibles: dict[str, DestructibleObjectSpec] = {}
    payoffs: list[PayoffPrimitiveSpec] = []
    state_edges: list[StateEdge] = []
    skill_stats_index: dict[str, set[str]] = {}
    skill_types_index: dict[str, set[str]] = {}
    skill_tags_index: dict[str, set[str]] = {}
    skill_weapons_index: dict[str, tuple[str, ...]] = {}
    skill_stat_sets_index: dict[str, dict[str, frozenset[str]]] = {}
    skill_level_fallbacks: dict[str, tuple[int, int]] = {}
    _level_notes: dict[str, list[tuple[bool, bool, int | None]]] = {}

    seen_destructible_names: set[str] = set()
    fall_delay_by_name: dict[str, float] = {}

    for rid, label, ds in ge_rows:
        ge = json.loads(ds)
        ge_id = str(ge.get("Id") or "")
        is_support = bool(ge.get("IsSupport"))
        act_rid = ge.get("ActiveSkill")

        # Keep player skills, unique/ascendancy granted skills, and player supports; skip monster skills
        if not (
            rid in gem_alias_effects
            or ge_id in gems_by_ge_id
            or (label or "").lower() in gems_by_name
            or is_support
            or ge_id.endswith("Player")
        ):
            continue
        if ge_id.startswith(("MP", "GS", "GA", "EG", "EA", "CG", "TC", "Monster")) or "[DNT-UNUSED]" in (label or ""):
            continue
        if not is_support and act_rid is None and ge_id not in gems_by_ge_id:
            continue

        gem_meta = gems_by_ge_id.get(ge_id) or gems_by_name.get((label or "").lower()) or {}
        display_name = str(gem_meta.get("name") or label or ge_id).strip()
        if not display_name or display_name.startswith("[DNT-UNUSED]"):
            continue

        # Resolve level row (default Lv20 for actives, Lv1 for single-level supports)
        lvl_rows = dict(
            conn.execute("SELECT level, rid FROM effect_levels WHERE effect=?", (rid,)).fetchall()
        )
        eff_level = level if level in lvl_rows else (1 if 1 in lvl_rows else (max(lvl_rows) if lvl_rows else None))
        lvl_data: dict[str, Any] = {}
        if eff_level is not None:
            raw_lvl = conn.execute(
                "SELECT data FROM records WHERE source='GrantedEffectsPerLevel' AND rid=?",
                (lvl_rows[eff_level],),
            ).fetchone()
            if raw_lvl:
                lvl_data = json.loads(raw_lvl[0])

        # Gather all stats across primary & additional stat sets at `eff_level` (plus constant/implicit)
        ss_ids = [s for s in (ge.get("StatSet"), *(ge.get("AdditionalStatSets") or ())) if s is not None]
        if not ss_ids:
            continue
        all_stats: dict[str, float | None] = {}
        per_ss_stats: list[dict[str, float | None]] = []
        for ss_rid in ss_ids:
            ss_map: dict[str, float | None] = {}
            q_rows = conn.execute(
                """
                SELECT s.name, f.low
                FROM facts f JOIN stats s ON s.rid=f.stat
                WHERE f.owner='GrantedEffectStatSets' AND f.owner_id=?
                  AND (f.level IS NULL OR f.level=?)
                ORDER BY CASE WHEN f.level IS NULL THEN 0 ELSE 1 END
                """,
                (ss_rid, eff_level),
            ).fetchall()
            for sname, low in q_rows:
                ss_map[sname] = low
                # Keep non-None value if already set unless overwritten by primary/leveled stat
                if sname not in all_stats or (low is not None and all_stats[sname] is None):
                    all_stats[sname] = low
            per_ss_stats.append(ss_map)

        # Decode ActiveSkillTypes (from sqlite ActiveSkillType if present, else PoB gems.json)
        st_names: set[str] = set()
        if act_rid is not None and int(act_rid) in active_skills and sqlite_ast_map:
            for tid in active_skills[int(act_rid)].get("ActiveSkillTypes") or ():
                if int(tid) in sqlite_ast_map:
                    st_names.add(sqlite_ast_map[int(tid)])
        if not st_names and gem_meta:
            for tid in gem_meta.get("skillTypes") or ():
                if int(tid) in pob_st_map:
                    st_names.add(pob_st_map[int(tid)])

        tags = tuple(sorted({str(t).lower() for t in (gem_meta.get("tags") or ()) if str(t).strip()}))
        weapons = tuple(str(w) for w in (gem_meta.get("weaponTypes") or ()) if str(w).strip())
        desc_low = str(gem_meta.get("description") or "").lower()

        cost_amounts = lvl_data.get("CostAmounts") or []
        mana_cost = float(cost_amounts[0]) if cost_amounts and cost_amounts[0] is not None else 0.0
        cast_time_s = float(ge.get("CastTime") or 0) / 1000.0
        cooldown_s = float(lvl_data.get("Cooldown") or 0) / 1000.0

        stat_keys = set(all_stats.keys())
        _fall_ms = _stat_val(all_stats, "skill_unscalable_fall_time_ms") or 0.0
        if _fall_ms > 0.0:
            fall_delay_by_name[display_name] = max(fall_delay_by_name.get(display_name, 0.0), _fall_ms)
            if display_name in destructibles and destructibles[display_name].expand_delay_s <= 0.0:
                from dataclasses import replace as _dc_replace

                destructibles[display_name] = _dc_replace(
                    destructibles[display_name], expand_delay_s=round(_fall_ms / 1000.0, 3)
                )
        skill_stats_index.setdefault(display_name, set()).update(stat_keys)
        for ss_rid, ss_map in zip(ss_ids, per_ss_stats):
            skill_stat_sets_index.setdefault(display_name, {})[f"{ge_id}:{ss_rid}"] = frozenset(ss_map)
        single_level_support = is_support and set(lvl_rows) == {1}
        fell_back = eff_level is not None and eff_level != level and not single_level_support
        _level_notes.setdefault(display_name, []).append((ge_id in gems_by_ge_id, fell_back, eff_level))
        skill_types_index.setdefault(display_name, set()).update(st_names)
        skill_tags_index.setdefault(display_name, set()).update(tags)
        if weapons and display_name not in skill_weapons_index:
            skill_weapons_index[display_name] = weapons

        # ------------------------------------------------------------------
        # 1) `spawns_destructible_object`
        # ------------------------------------------------------------------
        if not is_support and display_name not in seen_destructible_names:
            obj_kind = ""
            max_active = 0
            for stat_name, kind in _DESTRUCTIBLE_MAX_ACTIVE_STATS:
                v = _stat_val(all_stats, stat_name)
                if v is not None and v > 0:
                    obj_kind = kind
                    max_active = int(round(v))
                    break

            if not obj_kind:
                if "is_ice_crystal_explosion" in all_stats or "frost_wall_maximum_life" in all_stats:
                    obj_kind = "ice_crystal"
                    max_active = 1
                elif "is_shield_barricade_segment" in all_stats or "shield_wall_maximum_life" in all_stats:
                    obj_kind = "barricade_wall"
                    max_active = 2
                elif "is_bell_skill" in all_stats or "IsTempestBell" in st_names:
                    obj_kind = "bell_anvil"
                    max_active = 1

            # Exclude pure Shade/Clone skills without offensive object interaction unless explicit destructible
            if obj_kind:
                obj_hp = _stat_val(all_stats, *_DESTRUCTIBLE_HP_STATS)
                hit_limit_f = _stat_val(all_stats, *_DESTRUCTIBLE_HIT_LIMIT_STATS)
                hit_limit = int(round(hit_limit_f)) if hit_limit_f is not None and hit_limit_f > 0 else None
                wall_len_dm = _stat_val(all_stats, "wall_maximum_length")
                wall_len_m = round(wall_len_dm / 10.0, 2) if wall_len_dm is not None and wall_len_dm > 0 else None
                per_cast_f = _stat_val(
                    all_stats,
                    "grim_pillars_number_of_pillars_to_create",
                    "unique_nattblom_crystals_per_trigger",
                )
                per_cast = int(round(per_cast_f)) if per_cast_f is not None and per_cast_f > 0 else None
                shockwave_cd_ms = _stat_val(all_stats, "bell_shockwave_cooldown_ms", "anvil_shockwave_cooldown_ms") or 0.0
                ailment_thresh = _stat_val(all_stats, "spawned_object_ailment_threshold")
                # Prefer explosion/shockwave statset radius when present
                radii_dm = [
                    float(m["active_skill_base_area_of_effect_radius"])
                    for m in per_ss_stats
                    if m.get("active_skill_base_area_of_effect_radius") is not None
                ]
                blast_r_dm = radii_dm[-1] if radii_dm else 0.0
                sec_r_dm = _stat_val(all_stats, "active_skill_base_secondary_area_of_effect_radius") or 0.0
                dur_ms = _stat_val(all_stats, "base_skill_effect_duration", "base_secondary_skill_effect_duration") or 0.0
                exp_delay_ms = (
                    _stat_val(all_stats, "wall_expand_delay_ms", "skill_unscalable_fall_time_ms")
                    or fall_delay_by_name.get(display_name, 0.0)
                )
                rep_ms = _stat_val(all_stats, "base_cooldown_modifiable_repeat_interval_ms") or 0.0
                bolt_ms = _stat_val(all_stats, "orb_of_storms_base_bolt_frequency_ms") or 0.0
                req_combo = int(round(_stat_val(all_stats, "active_skill_required_number_of_combo_stacks") or 0.0))

                relevant_stats = tuple(
                    sorted(
                        k for k in all_stats
                        if any(
                            tok in k
                            for tok in (
                                "wall", "crystal", "bell", "anvil", "spawned_object",
                                "lightning_rod", "spike_slam", "mirror_of_refraction",
                                "orb_of_storms", "solar_orb", "frost_bomb", "vine_arrow",
                                "grim_pillars", "frozen_locus", "midnight_star",
                                "area_of_effect_radius", "effect_duration", "combo_stacks",
                                "repeat_interval",
                            )
                        )
                    )
                )

                destructibles[display_name] = DestructibleObjectSpec(
                    skill_name=display_name,
                    granted_effect_id=ge_id,
                    object_kind=obj_kind,
                    max_active=max(1, max_active),
                    per_cast_count=per_cast,
                    wall_length_m=wall_len_m,
                    object_hp=obj_hp,
                    hit_limit=hit_limit,
                    shockwave_cd_s=round(shockwave_cd_ms / 1000.0, 3),
                    ailment_threshold=ailment_thresh,
                    blast_radius_m=round(blast_r_dm / 10.0, 2),
                    secondary_radius_m=round(sec_r_dm / 10.0, 2),
                    duration_s=round(dur_ms / 1000.0, 2),
                    cast_time_s=round(cast_time_s, 3),
                    cooldown_s=round(cooldown_s, 3),
                    mana_cost=round(mana_cost, 1),
                    expand_delay_s=round(exp_delay_ms / 1000.0, 3),
                    repeat_interval_s=round(rep_ms / 1000.0, 3),
                    required_combo=req_combo,
                    can_be_culled=("can be culled" in desc_low),
                    always_primed_for_stun=("always primed for stun" in desc_low or "active_skill_show_crush_range" in all_stats),
                    always_crit_target=("always critical hits" in desc_low),
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=relevant_stats,
                    bolt_interval_s=round(bolt_ms / 1000.0, 3),
                )
                seen_destructible_names.add(display_name)

        # ------------------------------------------------------------------
        # 2) `destroy_object_trigger` (explicit object-shattering stats)
        # ------------------------------------------------------------------
        src_kind = "support" if is_support else "skill"
        if "destroy_frost_wall_segment_on_hit" in all_stats:
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind=src_kind,
                    primitive_kind="destroy_object_trigger",
                    trigger_event="on_hit",
                    debuff_or_state="ice_crystal",
                    blast_radius_m=round((_stat_val(all_stats, "active_skill_base_area_of_effect_radius") or 0.0) / 10.0, 2),
                    cast_time_s=cast_time_s,
                    cooldown_s=cooldown_s,
                    mana_cost=mana_cost,
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=("destroy_frost_wall_segment_on_hit",),
                    detail="Explicitly destroys Frost Wall / Ice Crystal segments on hit",
                )
            )
        if "support_warcries_explode_ice_crystals" in all_stats:
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind="support",
                    primitive_kind="destroy_object_trigger",
                    trigger_event="on_warcry",
                    debuff_or_state="ice_crystal",
                    stat_ids=("support_warcries_explode_ice_crystals",),
                    detail="Warcries explode Ice Crystals",
                )
            )

        # ------------------------------------------------------------------
        # 3) `per_target_aoe_payoff` / `consumes_debuff`
        # ------------------------------------------------------------------
        # Prefer explosion statSet radius over Pulse/base radius for multi-part AoE payoffs (e.g. Elemental Sundering 1.6 m vs 5.0 m Pulse).
        _payoff_radii_dm = [
            float(m["active_skill_base_area_of_effect_radius"])
            for m in per_ss_stats
            if m.get("active_skill_base_area_of_effect_radius") is not None
        ]
        if "elemental_sundering_number_of_explosion_allowed" in all_stats and len(_payoff_radii_dm) >= 2:
            blast_r_m = round(_payoff_radii_dm[-1] / 10.0, 2)
        else:
            blast_r_m = round((_stat_val(all_stats, "active_skill_base_area_of_effect_radius") or 0.0) / 10.0, 2)
        prolif = int(
            round(
                _stat_val(
                    all_stats,
                    "herald_of_chayula_active_maximum_proliferation_depth",
                    "snap_maximum_proliferation_depth",
                )
                or 0.0
            )
        )
        max_expl_f = _stat_val(
            all_stats,
            "elemental_sundering_number_of_explosion_allowed",
            "hexblast_maximum_number_of_explosions",
            "empyrean_descent_number_of_explosions",
        )
        max_expl = int(round(max_expl_f)) if max_expl_f is not None and max_expl_f > 0 else None

        if "skill_deal_X_chaos_damage_per_decay_consumed" in all_stats or "herald_of_chayula_active_maximum_proliferation_depth" in all_stats:
            trig = "manual_detonate" if "herald_of_chayula_active_maximum_proliferation_depth" in all_stats else "on_killing_blow"
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind=src_kind,
                    primitive_kind="per_target_aoe_payoff",
                    trigger_event=trig,
                    debuff_or_state="decay",
                    blast_radius_m=blast_r_m or 2.0,
                    max_explosions=max_expl,
                    prolif_depth=prolif,
                    cast_time_s=cast_time_s,
                    cooldown_s=cooldown_s,
                    mana_cost=mana_cost,
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=tuple(sorted(k for k in all_stats if "decay" in k or "proliferation" in k)),
                    detail="Consumes Decay to trigger Chaos AoE explosion per target",
                )
            )

        if "base_decay_to_consume_per_minute" in all_stats or "base_chaos_damage_to_deal_per_minute_if_target_has_decay" in all_stats:
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind=src_kind,
                    primitive_kind="consumes_debuff",
                    trigger_event="on_hit",
                    debuff_or_state="decay",
                    blast_radius_m=blast_r_m,
                    cast_time_s=cast_time_s,
                    cooldown_s=cooldown_s,
                    mana_cost=mana_cost,
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=tuple(sorted(k for k in all_stats if "decay" in k)),
                    detail="Consumes Decay for 10x Chaos DoT",
                )
            )
            state_edges.append(StateEdge(display_name, src_kind, "consumer", "decay", "base_decay_to_consume_per_minute"))

        if "skill_grants_apply_X_decay_on_hit_with_non_herald_attacks" in all_stats or "base_decay_to_inflict_per_minute" in all_stats:
            ev_stat = (
                "skill_grants_apply_X_decay_on_hit_with_non_herald_attacks"
                if "skill_grants_apply_X_decay_on_hit_with_non_herald_attacks" in all_stats
                else "base_decay_to_inflict_per_minute"
            )
            state_edges.append(StateEdge(display_name, src_kind, "producer", "decay", ev_stat))

        if max_expl is not None or (prolif > 0 and "skill_deal_X_chaos_damage_per_decay_consumed" not in all_stats and "herald_of_chayula_active_maximum_proliferation_depth" not in all_stats):
            debuff = "curse" if "hexblast_maximum_number_of_explosions" in all_stats else "elemental_ailment"
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind=src_kind,
                    primitive_kind="per_target_aoe_payoff",
                    trigger_event="manual_detonate",
                    debuff_or_state=debuff,
                    blast_radius_m=blast_r_m,
                    max_explosions=max_expl,
                    prolif_depth=prolif,
                    cast_time_s=cast_time_s,
                    cooldown_s=cooldown_s,
                    mana_cost=mana_cost,
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=tuple(sorted(k for k in all_stats if "explosion" in k or "proliferation" in k or "hexblast" in k)),
                    detail="Per-target AoE detonation consuming debuff/ailment",
                )
            )

        if "living_bomb_damage_threshold_%_of_ailment_threshold" in all_stats or "shattering_palm_debuff_damage_threshold" in all_stats:
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind=src_kind,
                    primitive_kind="per_target_aoe_payoff",
                    trigger_event="on_hit",
                    debuff_or_state="damage_threshold_bomb",
                    blast_radius_m=blast_r_m,
                    max_explosions=int(round(_stat_val(all_stats, "living_bomb_base_number_of_bombs_allowed") or 1)),
                    cast_time_s=cast_time_s,
                    cooldown_s=cooldown_s,
                    mana_cost=mana_cost,
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=tuple(sorted(k for k in all_stats if "bomb" in k or "shattering_palm" in k)),
                    detail="Damage-threshold AoE detonation on target",
                )
            )

        if "blood_hunt_X_blood_loss_consumed_to_explode" in all_stats:
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind=src_kind,
                    primitive_kind="consumes_debuff",
                    trigger_event="on_hit",
                    debuff_or_state="bleeding",
                    blast_radius_m=blast_r_m or 1.3,
                    cast_time_s=cast_time_s,
                    cooldown_s=cooldown_s,
                    mana_cost=mana_cost,
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=("blood_hunt_X_blood_loss_consumed_to_explode", "blood_hunt_explosion_%_blood_loss_to_deal_as_life_loss"),
                    detail="Consumes Bleeding / Blood Loss for AoE explosion",
                )
            )

        if "kill_enemy_on_hit_if_under_10%_life" in all_stats or ("crushing_blow" in all_stats and "active_skill_show_crush_range" in all_stats and not is_support and display_name not in seen_destructible_names):
            is_cull = "kill_enemy_on_hit_if_under_10%_life" in all_stats
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind=src_kind,
                    primitive_kind="per_target_aoe_payoff",
                    trigger_event="on_cull" if is_cull else "on_heavy_stun",
                    debuff_or_state="cullable" if is_cull else "primed_for_stun",
                    blast_radius_m=blast_r_m or 2.0,
                    cast_time_s=cast_time_s,
                    cooldown_s=cooldown_s,
                    mana_cost=mana_cost,
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=tuple(sorted(k for k in all_stats if "kill_enemy" in k or "crushing_blow" in k or "grant_X_" in k)),
                    detail="Cull charge generator" if is_cull else "Heavy Stun AoE shockwave on Primed for Stun target",
                )
            )

        # ------------------------------------------------------------------
        # 4) `on_kill_explosion` (Heralds, Contagion, Overkill, Blood Loss)
        # ------------------------------------------------------------------
        if any(
            k in all_stats
            for k in (
                "herald_of_ash_%_overkill_damage_as_fire_attack_damage",
                "display_herald_of_ice_behaviour",
                "herald_of_thunder_storm_max_hits",
                "skill_herald_bleeding_enemies_explode_for_%_blood_loss_as_unscalable_physical_damage",
                "herald_of_agony_poison_spread_on_kill_radius_base_magnitude_to_grant",
                "contagion_spread_magnitude_+%_final",
                "corpse_explosion_monster_life_permillage_physical",
                "support_trigger_empowered_fire_explosion_on_kill",
                "trigger_bone_shrapnel_explosion_on_killing_pinned_enemy",
            )
        ):
            if "herald_of_ash_%_overkill_damage_as_fire_attack_damage" in all_stats:
                trig, state = "on_overkill", "overkill"
            elif "display_herald_of_ice_behaviour" in all_stats:
                trig, state = "on_shatter", "freeze"
            elif "herald_of_thunder_storm_max_hits" in all_stats:
                trig, state = "on_kill", "shock"
            elif "skill_herald_bleeding_enemies_explode_for_%_blood_loss_as_unscalable_physical_damage" in all_stats:
                trig, state = "on_kill", "bleeding"
            elif "contagion_spread_magnitude_+%_final" in all_stats:
                trig, state = "on_kill", "chaos_dot"
            elif "corpse_explosion_monster_life_permillage_physical" in all_stats:
                trig, state = "manual_detonate", "corpse"
            else:
                trig, state = "on_kill", "enemy_kill"
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind=src_kind,
                    primitive_kind="on_kill_explosion",
                    trigger_event=trig,
                    debuff_or_state=state,
                    blast_radius_m=blast_r_m,
                    cast_time_s=cast_time_s,
                    cooldown_s=cooldown_s,
                    mana_cost=mana_cost,
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=tuple(sorted(k for k in all_stats if any(w in k for w in ("herald", "contagion", "corpse_explosion", "on_kill", "overkill")))),
                    detail=f"On-kill/corpse explosion or spread ({state})",
                )
            )

        # ------------------------------------------------------------------
        # 5) `chain_fork_split`
        # ------------------------------------------------------------------
        chains = int(round(_stat_val(all_stats, "number_of_chains") or 0.0))
        forks = "projectiles_fork" in all_stats
        splits = int(round(_stat_val(all_stats, "projectile_number_to_split") or 0.0))
        terrain_chain = "projectile_chain_from_terrain_chance_%" in all_stats
        if chains > 0 or forks or splits > 0 or terrain_chain:
            payoffs.append(
                PayoffPrimitiveSpec(
                    source_name=display_name,
                    source_kind=src_kind,
                    primitive_kind="chain_fork_split",
                    trigger_event="on_chain",
                    debuff_or_state="chain_fork_split",
                    chain_count=chains,
                    forks=forks,
                    split_count=splits,
                    cast_time_s=cast_time_s,
                    cooldown_s=cooldown_s,
                    mana_cost=mana_cost,
                    weapon_types=weapons,
                    tags=tags,
                    skill_types=tuple(sorted(st_names)),
                    stat_ids=tuple(
                        k for k in ("number_of_chains", "projectiles_fork", "projectile_number_to_split", "projectile_chain_from_terrain_chance_%")
                        if k in all_stats
                    ),
                    detail=f"chains={chains} fork={forks} split={splits}",
                )
            )

        # ------------------------------------------------------------------
        # 6) Impale & ActiveSkillType Producer / Consumer State Edges
        # ------------------------------------------------------------------
        if "inflict_impale_X_times_on_hit" in all_stats or "inflict_X_impales_on_hit_per_monster_power" in all_stats:
            state_edges.append(StateEdge(display_name, src_kind, "producer", "impale", "inflict_impale_X_times_on_hit"))
        if any(
            k in all_stats
            for k in (
                "blade_vortex_damage_+%_final_per_additional_impale_extracted",
                "extract_up_to_X_additional_impale_stacks_on_hit",
                "graven_stakes_explosion_hit_damage_+%_final_per_impale_on_attached_target",
                "spells_can_extract_impale",
            )
        ):
            state_edges.append(StateEdge(display_name, src_kind, "consumer", "impale", "impale_extraction"))

        for st_name in sorted(st_names):
            mapped = _SKILLTYPE_STATE_MAP.get(st_name)
            if mapped:
                role, state = mapped
                state_edges.append(StateEdge(display_name, src_kind, role, state, f"SkillType.{st_name}"))

    # A display name can cover several effects. The gem's own effect decides. Without one, any
    # effect that fell back marks the name.
    for name, notes in _level_notes.items():
        own = [n for n in notes if n[0]] or notes
        bad = [n for n in own if n[1]]
        if bad:
            skill_level_fallbacks[name] = (int(level), int(bad[0][2]))

    return (
        destructibles,
        payoffs,
        state_edges,
        skill_stats_index,
        skill_types_index,
        skill_tags_index,
        skill_weapons_index,
        skill_stat_sets_index,
        skill_level_fallbacks,
    )


def _extract_tree_and_unique_primitives(
    tree_json_path: Path | None,
    uniques_dir: Path | None,
) -> tuple[list[PayoffPrimitiveSpec], list[StateEdge]]:
    """Extract explicit ascendancy, keystone, and unique item primitives."""
    payoffs: list[PayoffPrimitiveSpec] = []
    edges: list[StateEdge] = []

    if tree_json_path is not None and tree_json_path.is_file():
        tree = json.loads(tree_json_path.read_text(encoding="utf-8"))
        for node in (tree.get("nodes") or {}).values():
            if not isinstance(node, dict):
                continue
            asc = str(node.get("ascendancyName") or "").strip()
            is_ks = bool(node.get("isKeystone"))
            if not asc and not is_ks:
                continue
            name = str(node.get("name") or "").strip()
            src_kind = "keystone" if is_ks else "ascendancy"
            label = f"{asc}: {name}" if asc else name
            lines = [str(s) for s in (node.get("stats") or ())]
            for vo in node.get("variantOptions") or ():
                if isinstance(vo, dict):
                    lines.extend(str(s) for s in (vo.get("stats") or ()))
            joined = " | ".join(lines)
            low = joined.lower()

            if "explode" in low and ("on kill" in low or "killed by you" in low or "enemies you kill" in low):
                payoffs.append(
                    PayoffPrimitiveSpec(
                        source_name=label,
                        source_kind=src_kind,
                        primitive_kind="on_kill_explosion",
                        trigger_event="on_kill",
                        debuff_or_state="cursed_enemy" if "cursed" in low else "enemy_kill",
                        blast_radius_m=2.0,
                        detail=joined[:180],
                    )
                )
            if "warcries explode corpses" in low:
                payoffs.append(
                    PayoffPrimitiveSpec(
                        source_name=label,
                        source_kind=src_kind,
                        primitive_kind="on_kill_explosion",
                        trigger_event="on_warcry",
                        debuff_or_state="corpse",
                        blast_radius_m=2.0,
                        detail=joined[:180],
                    )
                )
            if "chance to chain" in low or "chains an additional time" in low:
                payoffs.append(
                    PayoffPrimitiveSpec(
                        source_name=label,
                        source_kind=src_kind,
                        primitive_kind="chain_fork_split",
                        trigger_event="on_chain",
                        debuff_or_state="chain_fork_split",
                        chain_count=1,
                        detail=joined[:180],
                    )
                )
            if "impales inflicted are spectral" in low or "empowered attacks impale" in low:
                edges.append(StateEdge(label, src_kind, "producer", "impale", "ascendancy_impale"))
            if "gain combo from all attack hits" in low:
                edges.append(StateEdge(label, src_kind, "producer", "combo", "martial_master_combo"))
            if "freeze you inflict can be consumed +1 times" in low:
                edges.append(StateEdge(label, src_kind, "producer", "freeze", "one_with_winter"))
            if "elemental infusion" in low or "infusion remnants" in low:
                edges.append(StateEdge(label, src_kind, "producer", "infusion", "infusion_modifier"))

    if uniques_dir is not None and uniques_dir.is_dir():
        for lua_file in sorted(uniques_dir.glob("*.lua")):
            txt = lua_file.read_text(encoding="utf-8", errors="ignore")
            for block in re.findall(r"\[\[(.*?)\]\]", txt, re.S):
                lines = [l.strip() for l in block.splitlines() if l.strip()]
                if len(lines) < 2:
                    continue
                uname = lines[0]
                body = " | ".join(lines[1:])
                low = body.lower()

                if "overkill damage to enemies within" in low:
                    matched_lines = [l for l in lines[1:] if "overkill" in l.lower()]
                    payoffs.append(
                        PayoffPrimitiveSpec(
                            source_name=uname,
                            source_kind="unique",
                            primitive_kind="on_kill_explosion",
                            trigger_event="on_overkill",
                            debuff_or_state="overkill",
                            blast_radius_m=2.0,
                            detail=" | ".join(matched_lines)[:180] or body[:180],
                        )
                    )
                elif "explode" in low and ("on kill" in low or "killed" in low or "critical kill" in low or "corpses" in low):
                    matched_lines = [l for l in lines[1:] if "explode" in l.lower()]
                    is_corpse = "corpse" in low and "on kill" not in low and "killed" not in low
                    payoffs.append(
                        PayoffPrimitiveSpec(
                            source_name=uname,
                            source_kind="unique",
                            primitive_kind="on_kill_explosion",
                            trigger_event="on_warcry" if (is_corpse and "warcr" in low) else ("manual_detonate" if is_corpse else "on_kill"),
                            debuff_or_state="impale" if "per impale" in low else ("corpse" if is_corpse else "enemy_kill"),
                            blast_radius_m=2.0,
                            detail=" | ".join(matched_lines)[:180] or body[:180],
                        )
                    )

                if any(p in low for p in ("chain an additional time", "chain 2 additional times", "chain +1 times", "chance to chain", "arrows fork", "spells fork", "split towards +")):
                    chains = 2 if "chain 2 additional" in low else (1 if "chain" in low else 0)
                    forks = "fork" in low and "cannot fork" not in low.replace("right ring slot: projectiles from spells cannot fork", "")
                    splits = 2 if "split towards +2" in low else (1 if "split towards +" in low else 0)
                    payoffs.append(
                        PayoffPrimitiveSpec(
                            source_name=uname,
                            source_kind="unique",
                            primitive_kind="chain_fork_split",
                            trigger_event="on_chain",
                            debuff_or_state="chain_fork_split",
                            chain_count=chains,
                            forks=forks,
                            split_count=splits,
                            detail=body[:200],
                        )
                    )

                if "do not count towards the number of hits bells take to destroy" in low:
                    edges.append(StateEdge(uname, "unique", "producer", "bell_infinite_hits", "akos_answer_bell"))
                if "impale" in low and ("hits with this weapon impale" in low or "critical hits impale" in low):
                    edges.append(StateEdge(uname, "unique", "producer", "impale", "unique_impale"))
                if "not destroy corpses when consuming them" in low:
                    edges.append(StateEdge(uname, "unique", "producer", "corpse", "unique_corpse_preserve"))

    return payoffs, edges


def extract_mechanic_primitives(
    db_path: Path | str | None = None,
    *,
    gems_json_path: Path | str | None = None,
    tree_json_path: Path | str | None = None,
    uniques_dir: Path | str | None = None,
    level: int = 20,
) -> PrimitiveCatalog:
    """Build a `PrimitiveCatalog` directly from `game.sqlite` + optional PoB2 metadata."""
    if sqlite3 is None:
        raise RuntimeError("sqlite3 is not available in this Python runtime")
    resolved_db = Path(db_path) if db_path is not None else default_game_sqlite_path()
    if resolved_db is None or not resolved_db.is_file():
        raise FileNotFoundError(
            "game.sqlite not found; build ./build/game-index/game.sqlite or set POE2_GAME_INDEX_DB"
        )

    resolved_gems = Path(gems_json_path) if gems_json_path is not None else default_gems_json_path()
    resolved_tree = Path(tree_json_path) if tree_json_path is not None else default_tree_json_path()
    resolved_uniques = Path(uniques_dir) if uniques_dir is not None else default_uniques_dir()

    gems_by_ge_id, gems_by_name, pob_st_map = _load_gems_metadata(resolved_gems)

    with GameIndex(resolved_db) as gi:
        conn = gi.db
        constants: dict[str, float] = {}
        for (ds,) in conn.execute("SELECT data FROM records WHERE source='GameConstants'").fetchall():
            d = json.loads(ds)
            div = float(d.get("Divisor") or 1.0)
            constants[str(d["Id"])] = float(d.get("Value") or 0.0) / (div if div != 0 else 1.0)

        (
            destructibles,
            skill_payoffs,
            skill_edges,
            skill_stats_index,
            skill_types_index,
            skill_tags_index,
            skill_weapons_index,
            skill_stat_sets_index,
            skill_level_fallbacks,
        ) = _extract_player_skills_from_sqlite(conn, level, gems_by_ge_id, gems_by_name, pob_st_map)

    extra_payoffs, extra_edges = _extract_tree_and_unique_primitives(resolved_tree, resolved_uniques)

    # Deduplicate payoffs & state edges deterministically
    dedup_payoffs: list[PayoffPrimitiveSpec] = []
    seen_p: set[tuple[str, str, str, str]] = set()
    for p in (*skill_payoffs, *extra_payoffs):
        key = (p.source_name, p.source_kind, p.primitive_kind, p.debuff_or_state)
        if key not in seen_p:
            seen_p.add(key)
            dedup_payoffs.append(p)

    dedup_edges: list[StateEdge] = []
    seen_e: set[tuple[str, str, str, str]] = set()
    for e in (*skill_edges, *extra_edges):
        key = (e.source_name, e.source_kind, e.role, e.state)
        if key not in seen_e:
            seen_e.add(key)
            dedup_edges.append(e)

    return PrimitiveCatalog(
        destructible_objects=destructibles,
        payoffs=dedup_payoffs,
        state_edges=dedup_edges,
        game_constants=constants,
        skill_stats_index=skill_stats_index,
        skill_types_index=skill_types_index,
        skill_tags_index=skill_tags_index,
        skill_weapons_index=skill_weapons_index,
        skill_stat_sets_index=skill_stat_sets_index,
        skill_level_fallbacks=skill_level_fallbacks,
        requested_level=int(level),
        db_path=str(resolved_db),
    )
