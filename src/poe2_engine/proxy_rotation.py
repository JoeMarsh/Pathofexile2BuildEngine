"""Generic bounded target-proxy rotation pricer (boss + N spawned objects).

Extends the paid-rotation discipline of `blade_rotation.py`, `shatter_timing.py`,
and `rotation_optimizer.py` to any destructible or hittable spawned object
(`Shield Wall`, `Tempest Bell`, `Molten Forge`, `Hollow Focus`, `Frost Wall`,
`Glacial Bolt`, `Grim Pillars`, `Lightning Rod`, `Earthshatter`, `Orb of Storms`,
etc.) without hardcoding skill-pair multipliers.

Strict 3-tier confidence gate:
- Normal training, scoring, and site exports call `price_proxy_rotation(..., allow_tier2=False)`.
  Any interaction whose `verified_interactions.json` status is not `"verified"`
  receives strictly **0 DPS credit** (`active=False`, `bonus_dps=0.0`).
- `allow_tier2=True` is permitted ONLY in read-only hypothesis exploration
  (`scripts/combo_hypotheses.py`).
- `"disproved"` and unknown (Tier 3) interactions ALWAYS return **0 DPS credit**,
  even when `allow_tier2=True`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from poe2_engine.credit_decisions import CreditDecision, EventEvidence, decision
from poe2_engine.mechanic_primitives import (
    DestructibleObjectSpec,
    InteractionRegistry,
    VerifiedInteraction,
    classify_interaction_tier,
    load_verified_interactions,
    rule_eligibility,
)
from poe2_engine.rotation_optimizer import WEAPON_OR_SKILL_SWAP_SECONDS

DEFAULT_BOSS_HITBOX_RADIUS_M = 0.50
SUSTAINED_HORIZON_SECONDS = 60.0
EARTHSHATTER_EXPLOSION_TO_SLAM_RATIO = 5.07 / 1.40  # L20 StatSet 2 EarthshatterSpikePlayer (507%) vs StatSet 1 Slam (140%)
LIGHTNING_ARROW_ROD_BURST_DELAY_S = 0.10  # skill_lightning_rod_burst_delay_ms_override_on_damaging_lightning_rod = 100
DEFAULT_ROD_BURST_DELAY_S = 0.50  # default Lightning Rod charge-up delay without Lightning Arrow's 100ms override
LIGHTNING_ROD_BOSS_ROAM_RADIUS_M = 4.0  # conservative moving-boss arena radius (4m off-boss rods miss in Control 2)


@dataclass(frozen=True)
class ProxyActor:
    """Normalized combat stats for either the object spawner or the triggering consumer."""

    name: str
    average_hit: float = 0.0
    payoff_average_hit: float = 0.0  # Separate explosion/payoff statSet average hit (e.g. Earthshatter StatSet 2)
    own_dps: float = 0.0
    speed: float = 1.0  # uses/sec (attacks or casts per second)
    cast_time_s: float = 0.0
    cooldown_s: float = 0.0
    mana_cost: float = 0.0
    life_cost: float = 0.0
    hit_chance_pct: float = 100.0
    blast_radius_m: float = 0.0
    aoe_mod: float = 1.0
    weapon_set: int = 1
    chains: int = 0
    forks: bool = False
    decay_on_hit: float = 0.0
    payoff_per_decay: float = 0.0
    overkill_splash_frac: float = 0.0
    unlimited_bell_hits: bool = False
    destroy_on_hit: bool = False
    tags: tuple[str, ...] = ()
    stat_ids: tuple[str, ...] = ()
    weapon_types: tuple[str, ...] = ()

    @property
    def effective_action_s(self) -> float:
        if self.speed > 0:
            return max(1.0 / self.speed, self.cast_time_s if self.cast_time_s > 0 else 0.0)
        return max(0.15, self.cast_time_s or 1.0)

    @property
    def effective_rate(self) -> float:
        base = self.speed if self.speed > 0 else (1.0 / max(0.15, self.cast_time_s or 1.0))
        if self.cooldown_s > 0:
            return min(base, 1.0 / self.cooldown_s)
        return base

    @property
    def hit_prob(self) -> float:
        return min(1.0, max(0.0, float(self.hit_chance_pct or 100.0) / 100.0))


@dataclass(frozen=True)
class ProxyRotationResult:
    """Bounded pricing outcome for a boss + N target-proxy rotation."""

    active: bool
    tier: int  # 1 = verified, 2 = unverified_hypothesis, 3 = disproved/unknown
    status: str  # "verified" | "unverified_hypothesis" | "disproved" | "unknown"
    rule_id: str = ""
    blocked_reason: str = ""
    producer_name: str = ""
    consumer_name: str = ""
    solo_baseline_dps: float = 0.0
    realized_dps: float = 0.0
    bonus_dps: float = 0.0
    dps_lift: float = 1.0
    n_spawned: int = 0
    k_overlap: int = 0
    hits_to_break: int = 0
    cycle_seconds: float = 0.0
    cycle_mana: float = 0.0
    cycle_life: float = 0.0
    mana_throttle_mult: float = 1.0
    effective_blast_radius_m: float = 0.0
    note: str = ""
    verification_questions: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)
    # Every component this pricing allowed or denied, with the reason.
    decisions: tuple[CreditDecision, ...] = ()


def proxy_actor_from_witness(
    witness: Any,
    *,
    geo: Any = None,
    tags: tuple[str, ...] = (),
    stat_ids: tuple[str, ...] = (),
    destroy_on_hit: bool = False,
    unlimited_bell_hits: bool = False,
    chains: int | None = None,
    weapon_types: tuple[str, ...] = (),
) -> ProxyActor:
    """Convert a PoB2 `GroupWitness` (and optional `ResolvedSkillGeometry`) into a `ProxyActor`.

    Uses duck-typing so `proxy_rotation.py` has zero circular imports with `pob_runtime.py`
    or `skill_geometry.py`.
    """
    spd = float(getattr(witness, "speed", 0.0) or 0.0)
    if geo is not None and float(getattr(geo, "attack_rate", 0.0) or 0.0) > 0:
        spd = min(spd, float(geo.attack_rate)) if spd > 0 else float(geo.attack_rate)
    own_dps = float(getattr(witness, "impact_dps", 0.0) or getattr(witness, "own_dps", 0.0) or 0.0)
    avg_hit = float(getattr(witness, "average_damage", 0.0) or 0.0)
    if avg_hit <= 0 and own_dps > 0 and spd > 0:
        avg_hit = own_dps / spd
    radius_m = float(getattr(geo, "radius_m", 0.0) or 0.0)
    already_scaled_radius = radius_m > 0.0
    if not already_scaled_radius:
        area_dm = float(getattr(witness, "area_radius", 0.0) or 0.0)
        if area_dm > 0.0:
            radius_m = area_dm / 10.0
            already_scaled_radius = True
    # Avoid double-scaling: if radius_m came from already-scaled geo.radius_m or
    # witness.area_radius, record aoe_mod=1.0 on ProxyActor; otherwise preserve aoe_mod
    # so price_proxy_rotation scales unscaled base radii once.
    aoe_mod = (
        1.0
        if already_scaled_radius
        else float(
            getattr(geo, "aoe_mod", 0.0)
            or getattr(witness, "area_of_effect_mod", 0.0)
            or 1.0
        )
    )
    cd_s = max(
        float(getattr(witness, "cooldown", 0.0) or 0.0),
        float(getattr(geo, "cooldown_s", 0.0) or 0.0),
    )
    resolved_chains = (
        max(0, int(chains))
        if chains is not None
        else max(
            0,
            int(round(float(getattr(witness, "chain_count", 0) or getattr(witness, "chains", 0) or 0))),
            int(round(float(getattr(geo, "chain", 0) or getattr(geo, "chain_count", 0) or 0))) if geo is not None else 0,
        )
    )
    return ProxyActor(
        name=str(getattr(witness, "gem_name", "") or ""),
        average_hit=avg_hit,
        payoff_average_hit=float(getattr(witness, "explosion_average_damage", 0.0) or 0.0),
        own_dps=own_dps,
        speed=spd,
        cooldown_s=cd_s,
        mana_cost=float(getattr(witness, "mana_cost", 0.0) or 0.0),
        life_cost=float(getattr(witness, "life_cost", 0.0) or 0.0),
        hit_chance_pct=float(getattr(witness, "hit_chance", 100.0) or 100.0),
        blast_radius_m=radius_m,
        aoe_mod=aoe_mod,
        weapon_set=int(getattr(witness, "weapon_set", 1) or 1),
        chains=resolved_chains,
        decay_on_hit=float(getattr(witness, "decay_on_hit", 0.0) or 0.0),
        unlimited_bell_hits=unlimited_bell_hits,
        destroy_on_hit=destroy_on_hit,
        tags=tags,
        stat_ids=stat_ids,
        weapon_types=tuple(weapon_types),
    )


def _compute_mana_throttle(
    cycle_mana: float,
    cycle_seconds: float,
    *,
    stats: Any = None,
    mana_pool: float = 0.0,
    mana_regen: float = 0.0,
) -> float:
    """Compute sustained 60s Mana throttle, matching `rotation_optimizer.mana_sustainability_factor`."""
    if cycle_mana <= 1e-6 or cycle_seconds <= 1e-6:
        return 1.0
    if stats is not None:
        if bool(getattr(stats, "blood_magic", False)):
            return 1.0
        from .rotation_optimizer import mana_income
        pool, rec = 0.0, mana_income(stats, SUSTAINED_HORIZON_SECONDS)
    else:
        if mana_pool <= 0 and mana_regen <= 0:
            # Caller did not supply resource budget -> do not fabricate a fake cap
            return 1.0
        pool = max(0.0, float(mana_pool))
        rec = max(0.0, float(mana_regen))
    spend_rate = cycle_mana / cycle_seconds
    avail_rate = (pool / SUSTAINED_HORIZON_SECONDS) + rec
    if spend_rate <= avail_rate:
        return 1.0
    return min(1.0, max(0.15, avail_rate / spend_rate))


def compute_spatial_overlap(
    *,
    n_spawned: int,
    blast_radius_m: float,
    spacing_m: float,
    wall_length_m: float | None,
    max_rule_overlap: int,
    boss_hitbox_radius_m: float = DEFAULT_BOSS_HITBOX_RADIUS_M,
) -> int:
    """Compute geometric overlap count `k_overlap` of simultaneous proxy blasts on a boss hitbox."""
    if n_spawned <= 0 or max_rule_overlap <= 0:
        return 0
    if max_rule_overlap == 1:
        return 1
    d = max(0.30, float(spacing_m or 0.9))
    r_eff = max(0.0, float(blast_radius_m)) + max(0.0, float(boss_hitbox_radius_m))
    if wall_length_m is not None and wall_length_m > 0:
        # Linear / arc wall placed tangent to or across the boss: center segment + symmetric flanks
        geo_cap = 1 + 2 * int(math.floor(r_eff / d))
    else:
        # Clustered objects (bells, pillars, spikes, lightning rods) placed around a boss:
        # footprint radius scales with sqrt(n_spawned) rather than packing every object into 0.6 m.
        cluster_r = max(0.6, d * math.sqrt(max(1, n_spawned)))
        if r_eff >= cluster_r:
            geo_cap = n_spawned
        else:
            geo_cap = max(1, int(math.floor(n_spawned * (r_eff / cluster_r) ** 2)))
    return max(1, min(n_spawned, geo_cap, max_rule_overlap))


def _endpoints_match(rule: VerifiedInteraction, obj: DestructibleObjectSpec, consumer: ProxyActor) -> bool:
    """A rule priced by ID or object must still describe this producer and consumer."""
    prims = {"spawns_destructible_object"}
    c_prims = {"chain_fork_split"} if (consumer.chains > 0 or consumer.forks) else (
        {"destroy_object_trigger"} if consumer.destroy_on_hit else set())
    if rule.consumer.primitive:
        c_prims = c_prims | {rule.consumer.primitive}
    return bool(
        rule.producer.matches(obj.skill_name, tags=set(obj.tags), stats=set(obj.stat_ids), primitives=prims)
        and rule.consumer.matches(consumer.name, tags=set(consumer.tags), stats=set(consumer.stat_ids),
                                  primitives=c_prims)
    )


def price_proxy_rotation(
    obj: DestructibleObjectSpec,
    spawner: ProxyActor,
    consumer: ProxyActor,
    *,
    registry: InteractionRegistry | None = None,
    interaction: VerifiedInteraction | None = None,
    rule_id: str | None = None,
    allow_tier2: bool = False,
    spawner_geo: Any = None,
    consumer_geo: Any = None,
    stats: Any = None,
    mana_pool: float = 0.0,
    mana_regen: float = 0.0,
    boss_hitbox_radius_m: float = DEFAULT_BOSS_HITBOX_RADIUS_M,
    segment_spacing_m: float | None = None,
    payoff_hit_override: float | None = None,
    event_evidence: EventEvidence | None = None,
) -> ProxyRotationResult:
    """Price a boss + N target-proxy rotation with strict Tier 1 / 2 / 3 gating.

    Parameters
    ----------
    obj:
        `DestructibleObjectSpec` extracted from `game.sqlite` (object HP, hit limit,
        wall length, duration, blast radius, cooldown, etc.).
    spawner:
        `ProxyActor` for the object-spawning skill (hit/explosion damage, cast speed, mana).
    consumer:
        `ProxyActor` for the interacting / detonating skill (boss DPS, hit damage, attack rate).
    allow_tier2:
        MUST remain `False` in normal training, scoring, and site exports. Only
        `scripts/combo_hypotheses.py` may pass `allow_tier2=True`.
    event_evidence:
        Observed facts for an event-gated component such as a nearby cast. The
        official hooks never supply it, so an unobserved prerequisite prices at
        zero there. Instrumented traces and controls name their source.
    """
    solo_dps = max(0.0, float(consumer.own_dps or (consumer.average_hit * consumer.effective_rate)))

    # 1. Resolve interaction tier via verified_interactions.json
    excluded: list[tuple[VerifiedInteraction, str]] = []
    if interaction is not None:
        rule = interaction
        tier = rule.tier
    else:
        tier, rule = classify_interaction_tier(
            obj.skill_name,
            consumer.name,
            registry=registry,
            rule_id=rule_id,
            producer_tags=set(obj.tags),
            consumer_tags=set(consumer.tags),
            producer_stats=set(obj.stat_ids),
            consumer_stats=set(consumer.stat_ids) if consumer.stat_ids else None,
            rejected=excluded,
            producer_primitives={"spawns_destructible_object"},
            consumer_primitives=(
                {"chain_fork_split"}
                if (consumer.chains > 0 or consumer.forks)
                else ({"destroy_object_trigger"} if consumer.destroy_on_hit else set())
            ),
        )

    status = rule.status if rule is not None else "unknown"
    resolved_id = rule.id if rule is not None else (rule_id or "")
    questions = rule.verification_questions if rule is not None else ()

    # HARD GATE: Tier 3 (disproved or unknown) is ALWAYS 0 DPS credit
    if rule is None or tier >= 3 or rule.is_disproved:
        return ProxyRotationResult(
            active=False,
            tier=3,
            status=status,
            rule_id=resolved_id,
            blocked_reason="disproved_interaction" if (rule and rule.is_disproved) else "unknown_tier3_interaction",
            producer_name=obj.skill_name,
            consumer_name=consumer.name,
            solo_baseline_dps=round(solo_dps, 2),
            realized_dps=round(solo_dps, 2),
            bonus_dps=0.0,
            dps_lift=1.0,
            verification_questions=questions,
            decisions=tuple(
                decision(r, "eligibility", obj.skill_name, consumer.name, allowed=False, reason=why,
                         source="proxy_rotation.price_proxy_rotation")
                for r, why in excluded
            ),
        )

    # HARD GATE: Tier 2 (unverified_hypothesis) gets strictly 0 DPS credit when allow_tier2=False
    if tier == 2 and not allow_tier2:
        return ProxyRotationResult(
            active=False,
            tier=2,
            status=status,
            rule_id=resolved_id,
            blocked_reason="tier2_unverified_hypothesis",
            producer_name=obj.skill_name,
            consumer_name=consumer.name,
            solo_baseline_dps=round(solo_dps, 2),
            realized_dps=round(solo_dps, 2),
            bonus_dps=0.0,
            dps_lift=1.0,
            verification_questions=questions,
        )

    # HARD GATE: the rule's own requirements and exclusions. This also covers a
    # rule supplied by ID or object, which skips endpoint matching above.
    decisions: list[CreditDecision] = []
    source = "proxy_rotation.price_proxy_rotation"
    c_stats: set[str] | None = set(consumer.stat_ids) if consumer.stat_ids else None
    if c_stats is None and rule.eligibility.needs_consumer_stats:
        from poe2_engine.mechanic_primitives import known_skill_stats

        known = known_skill_stats(consumer.name)
        c_stats = set(known) if known is not None else None
    eligible, why = rule_eligibility(
        rule,
        producer_tags=obj.tags,
        consumer_tags=consumer.tags,
        producer_stats=obj.stat_ids,
        consumer_stats=c_stats,
    )
    if eligible and rule.pricing_constraints.interaction_mode == "shockwave_on_hit" and (
            consumer.speed <= 0 or {"herald", "warcry"} & set(consumer.tags)):
        # Some Heralds and Warcries carry the tag "attack". Nobody swings anything with them.
        eligible, why = False, "consumer_never_strikes"
    if eligible and (
        rule.id == "tempest_bell_strike_shockwave"
        or (
            rule.pricing_constraints.interaction_mode == "shockwave_on_hit"
            and (
                obj.skill_name.strip().lower() == "tempest bell"
                or "combo_only_stacks_from_hits_with_weapon_restriction" in set(obj.stat_ids)
            )
        )
    ):
        co_tags_low = {str(t).strip().lower() for t in (consumer.tags or ())}
        co_wtypes_low = {str(w).strip().lower() for w in (consumer.weapon_types or ())}
        if "strike" not in co_tags_low:
            eligible, why = False, "consumer_requires_strike"
        elif (
            spawner.weapon_set > 0
            and consumer.weapon_set > 0
            and spawner.weapon_set != consumer.weapon_set
        ):
            eligible, why = False, "weapon_set_mismatch"
        elif co_wtypes_low and not any(
            w in ("staff", "quarterstaff", "warstaff") or "quarterstaff" in w for w in co_wtypes_low
        ):
            eligible, why = False, "weapon_restriction_mismatch"
    if not eligible or not _endpoints_match(rule, obj, consumer):
        why = why or "endpoint_mismatch"
        decisions.append(decision(rule, "eligibility", obj.skill_name, consumer.name, allowed=False,
                                  reason=why, source=source))
        return ProxyRotationResult(
            active=False,
            tier=tier,
            status=status,
            rule_id=resolved_id,
            blocked_reason="ineligible:" + why,
            producer_name=obj.skill_name,
            consumer_name=consumer.name,
            solo_baseline_dps=round(solo_dps, 2),
            realized_dps=round(solo_dps, 2),
            bonus_dps=0.0,
            dps_lift=1.0,
            verification_questions=questions,
            decisions=tuple(decisions),
        )
    # Passing eligibility is credit-relevant only for a verified rule. An explored hypothesis is
    # recorded as eligible-but-denied so no allowed row ever belongs to an unverified rule.
    decisions.append(decision(rule, "eligibility", obj.skill_name, consumer.name, allowed=rule.is_verified,
                              reason="" if rule.is_verified else "rule_unverified:eligible_in_exploration_only",
                              amount=1.0, unit="flag", source=source))

    c = rule.pricing_constraints

    # 2. Resolve geometry & timing (preferring ResolvedSkillGeometry when supplied)
    move_speed_mod = float(getattr(stats, "move_speed_mod", 0.0) or 1.0)
    wall_len_m = float(getattr(spawner_geo, "wall_length_m", 0.0) or 0.0) or obj.wall_length_m
    expand_delay_s = float(getattr(spawner_geo, "wall_delay_s", 0.0) or 0.0) or obj.expand_delay_s
    spawner_cd_s = max(spawner.cooldown_s, obj.cooldown_s, float(getattr(spawner_geo, "cooldown_s", 0.0) or 0.0))
    duration_s = float(getattr(spawner_geo, "duration_s", 0.0) or 0.0) or obj.duration_s or 6.0

    spawner_action_s = (1.0 / spawner.speed) if spawner.speed > 0 else (obj.cast_time_s or 1.0)
    if spawner_geo is not None:
        s_geo_rate = float(getattr(spawner_geo, "attack_rate", 0.0) or 0.0)
        if s_geo_rate > 0:
            spawner_action_s = 1.0 / s_geo_rate
        s_eff_fn = getattr(spawner_geo, "effective_action_time_s", None)
        if callable(s_eff_fn):
            try:
                s_eff_s = float(s_eff_fn(move_speed_mod=move_speed_mod) or 0.0)
            except TypeError:
                s_eff_s = float(s_eff_fn(move_speed_mod) or 0.0)
            if s_eff_s > 0:
                spawner_action_s = max(spawner_action_s, s_eff_s)
    # The rate of a skill with a long cooldown is that of its cooldown. Placing it takes only the cast.
    if spawner.cooldown_s > 0 and obj.cast_time_s and spawner_action_s >= 0.95 * spawner.cooldown_s:
        spawner_action_s = min(spawner_action_s, obj.cast_time_s)

    consumer_cd_s = max(
        float(consumer.cooldown_s or 0.0),
        float(getattr(consumer_geo, "cooldown_s", 0.0) or 0.0),
    )
    base_c_action_s = (1.0 / consumer.speed) if consumer.speed > 0 else max(0.15, consumer.cast_time_s or 1.0)
    if consumer_geo is not None:
        c_geo_rate = float(getattr(consumer_geo, "attack_rate", 0.0) or 0.0)
        if c_geo_rate > 0:
            base_c_action_s = (1.0 / c_geo_rate)
        c_eff_fn = getattr(consumer_geo, "effective_action_time_s", None)
        if callable(c_eff_fn):
            try:
                c_eff_s = float(c_eff_fn(move_speed_mod=move_speed_mod) or 0.0)
            except TypeError:
                c_eff_s = float(c_eff_fn(move_speed_mod) or 0.0)
            if c_eff_s > 0:
                base_c_action_s = max(base_c_action_s, c_eff_s)
    consumer_action_s = max(0.05, base_c_action_s, consumer_cd_s)
    consumer_rate = 1.0 / consumer_action_s

    spacing_m = float(segment_spacing_m or c.default_segment_spacing_m or 0.9)

    # Effective blast radius (never double-scale when radius comes from already-scaled *_geo.radius_m)
    if c.interaction_mode in ("decay_detonation", "overkill_splash", "ailment_consume", "proxy_cull_stun"):
        c_geo_r = float(getattr(consumer_geo, "radius_m", 0.0) or 0.0)
        if c_geo_r > 0:
            base_r_m, aoe_mod = c_geo_r, 1.0
        elif consumer.blast_radius_m > 0:
            base_r_m, aoe_mod = consumer.blast_radius_m, consumer.aoe_mod
        else:
            base_r_m, aoe_mod = 2.0, consumer.aoe_mod
    else:
        s_geo_r = float(getattr(spawner_geo, "radius_m", 0.0) or 0.0)
        if s_geo_r > 0:
            base_r_m, aoe_mod = s_geo_r, 1.0
        elif spawner.blast_radius_m > 0:
            base_r_m, aoe_mod = spawner.blast_radius_m, spawner.aoe_mod
        else:
            base_r_m, aoe_mod = (obj.blast_radius_m or 2.0), spawner.aoe_mod
    eff_blast_r_m = base_r_m * math.sqrt(max(0.25, aoe_mod))

    # 3. Active spawned proxy count & geometric overlap cap
    if obj.per_cast_count is not None and obj.per_cast_count > 0:
        n_spawned = min(obj.max_active, obj.per_cast_count)
    elif wall_len_m is not None and wall_len_m > 0:
        n_spawned = max(1, int(math.floor(wall_len_m / max(0.35, spacing_m))))
    else:
        n_spawned = max(1, obj.max_active)

    k_overlap = compute_spatial_overlap(
        n_spawned=n_spawned,
        blast_radius_m=eff_blast_r_m,
        spacing_m=spacing_m,
        wall_length_m=wall_len_m,
        max_rule_overlap=c.max_overlapping_explosions_per_target,
        boss_hitbox_radius_m=boss_hitbox_radius_m,
    )
    # A rule that declares its multi-object overlap as a separate part prices one object until that
    # part is supported. The rule's own overlap cap is a ceiling, never evidence that overlap occurs.
    overlap_part = next(
        (p for p in rule.parts if p.id.endswith("_overlap") or p.id == "pillars_on_enemy"),
        None,
    )
    if overlap_part is not None and not overlap_part.supported and k_overlap > 1:
        decisions.append(decision(rule, overlap_part.id, obj.skill_name, consumer.name, allowed=False,
                                  reason=f"part_not_supported:{overlap_part.id}", denied_amount=k_overlap - 1,
                                  unit="objects", source=source, prerequisites={overlap_part.id: "unknown"}))
        k_overlap = 1

    # 4. Object HP & hit-limit cap
    consumer_hit = max(0.0, float(consumer.average_hit or (solo_dps / consumer_rate)))
    is_earthshatter_spike = (
        obj.skill_name.strip().lower() == "earthshatter"
        or obj.granted_effect_id == "EarthshatterPlayer"
    )
    spawner_slam_hit = max(0.0, float(spawner.average_hit or (spawner.own_dps * spawner_action_s)))
    if payoff_hit_override is not None:
        spawner_hit = max(0.0, float(payoff_hit_override))
    elif is_earthshatter_spike:
        # Earthshatter StatSet 2 (EarthshatterSpikePlayer Explosion, 507% @L20) is 3.62x StatSet 1 Slam (140%).
        spawner_hit = (
            float(spawner.payoff_average_hit)
            if spawner.payoff_average_hit > 0.0
            else (spawner_slam_hit * EARTHSHATTER_EXPLOSION_TO_SLAM_RATIO)
        )
    else:
        spawner_hit = spawner_slam_hit

    destroy_instant = bool(c.shatter_all_at_once or c.destroy_on_single_hit or consumer.destroy_on_hit)
    if destroy_instant:
        hits_to_break = 1
    elif obj.object_hp is not None and obj.object_hp > 0:
        hits_to_break = max(1, int(math.ceil(obj.object_hp / max(1.0, consumer_hit * consumer.hit_prob))))
        if obj.hit_limit is not None and obj.hit_limit > 0 and not consumer.unlimited_bell_hits:
            hits_to_break = min(hits_to_break, obj.hit_limit)
    elif obj.hit_limit is not None and obj.hit_limit > 0:
        hits_to_break = 0 if consumer.unlimited_bell_hits else obj.hit_limit
    else:
        hits_to_break = 1

    swap_s = (2.0 * WEAPON_OR_SKILL_SWAP_SECONDS) if (spawner.weapon_set != consumer.weapon_set and spawner.weapon_set > 0 and consumer.weapon_set > 0) else 0.0
    spawner_mana = spawner.mana_cost if spawner.mana_cost > 0 else obj.mana_cost
    spawner_life = spawner.life_cost

    # 5. Mode-specific cycle time, damage & resource pricing
    mode = c.interaction_mode
    cycle_s = 1.0
    cycle_mana = 0.0
    cycle_life = 0.0
    raw_dps = solo_dps
    note = ""

    if mode == "shatter_burst":
        if is_earthshatter_spike:
            # Earthshatter creates 1 Earthen pillar per slam (8.0s duration): pay `k` slams for `k` pillars
            # and clamp `k` so all placed pillars remain alive when the Warcry shatters them.
            max_pillars_in_dur = (
                max(1, int(math.floor(max(0.0, duration_s - base_c_action_s) / max(0.05, spawner_action_s))))
                if duration_s > 0.0
                else k_overlap
            )
            slams_per_cycle = max(1, min(k_overlap, max_pillars_in_dur))
            k_overlap = slams_per_cycle
            t_spawn = slams_per_cycle * spawner_action_s + expand_delay_s
            t_break = hits_to_break * base_c_action_s
            busy_s = t_spawn + t_break + swap_s
            cycle_s = max(0.20, spawner_cd_s, consumer_cd_s, busy_s)
            uses = float(hits_to_break)
            total_dmg = (
                (k_overlap * spawner_hit)
                + (slams_per_cycle * spawner_slam_hit * spawner.hit_prob)
                + (consumer_hit * uses * consumer.hit_prob)
            )
            raw_dps = total_dmg / cycle_s
            cycle_mana = (slams_per_cycle * spawner_mana) + (uses * consumer.mana_cost)
            cycle_life = (slams_per_cycle * spawner_life) + (uses * consumer.life_cost)
            note = (
                f"shatter_burst (earthshatter): k={k_overlap}/{n_spawned} pillars "
                f"({slams_per_cycle} slam(s) within {duration_s:.1f}s, R={eff_blast_r_m:.2f}m), "
                f"cycle={cycle_s:.2f}s"
            )
        else:
            t_spawn = spawner_action_s + expand_delay_s
            t_break = hits_to_break * consumer_action_s
            busy_s = t_spawn + t_break + swap_s
            cycle_s = max(0.20, spawner_cd_s, busy_s)
            # The player goes on with the breaking skill until the next object can be placed.
            uses = hits_to_break + max(0.0, cycle_s - busy_s) * consumer_rate
            total_dmg = (k_overlap * spawner_hit) + (consumer_hit * uses * consumer.hit_prob)
            raw_dps = total_dmg / cycle_s
            cycle_mana = spawner_mana + uses * consumer.mana_cost
            cycle_life = spawner_life + uses * consumer.life_cost
            note = (
                f"shatter_burst: k={k_overlap}/{n_spawned} overlap (R={eff_blast_r_m:.2f}m), "
                f"{hits_to_break} hit(s) to break, cycle={cycle_s:.2f}s"
            )

    elif mode == "shockwave_on_hit":
        # Bell / Anvil / Hollow Focus shockwave loop
        if obj.repeat_interval_s > 0:
            # Auto-spawned periodic proxy (e.g., Hollow Focus every 2.05s, bell_hit_limit=1)
            spawn_rate = 1.0 / obj.repeat_interval_s
            triggers_per_s = min(consumer_rate * consumer.hit_prob, spawn_rate)
            cycle_s = 1.0 / max(1e-6, triggers_per_s)
            raw_dps = solo_dps + (triggers_per_s * spawner_hit)
            cycle_mana = consumer.mana_cost * (consumer_rate * cycle_s)
            cycle_life = consumer.life_cost * (consumer_rate * cycle_s)
            hits_to_break = 1
            note = (
                f"periodic_proxy: {triggers_per_s:.2f} triggers/s "
                f"(interval={obj.repeat_interval_s:.2f}s), +{triggers_per_s * spawner_hit:.0f} DPS"
            )
        else:
            # Manual placement (Tempest Bell / Molten Forge) bounded by shockwave CD & hit limit
            sw_cd = max(0.05, obj.shockwave_cd_s) if obj.shockwave_cd_s > 0 else 0.30
            # A shockwave needs a hit, so it waits for the first one after the cooldown.
            strikes = max(1, math.ceil(sw_cd * consumer_rate - 1e-9))
            per_obj_rate = consumer_rate / (strikes - 1 + 1 / max(0.01, consumer.hit_prob))
            max_sw_in_dur = per_obj_rate * duration_s
            if consumer.unlimited_bell_hits or obj.hit_limit is None or obj.hit_limit <= 0:
                sw_per_obj = max_sw_in_dur
            else:
                sw_per_obj = min(float(obj.hit_limit), max_sw_in_dur)
            t_active = min(duration_s, sw_per_obj / max(1e-6, per_obj_rate))
            n_placed = k_overlap
            # Every placement spends its own combo. One window cannot fund several.
            combo_hits = obj.required_combo * n_placed
            t_combo = (combo_hits / max(1e-6, consumer_rate * consumer.hit_prob)) if obj.required_combo > 0 else 0.0
            if t_combo > SUSTAINED_HORIZON_SECONDS:
                decisions.append(decision(rule, "placement", obj.skill_name, consumer.name, allowed=False,
                                          reason="insufficient_combo", denied_amount=n_placed, source=source,
                                          prerequisites={"combo_per_placement": "missing"}))
                return ProxyRotationResult(
                    active=False, tier=tier, status=status, rule_id=resolved_id,
                    blocked_reason="insufficient_combo", producer_name=obj.skill_name,
                    consumer_name=consumer.name, solo_baseline_dps=round(solo_dps, 2),
                    realized_dps=round(solo_dps, 2), bonus_dps=0.0, dps_lift=1.0,
                    verification_questions=questions, decisions=tuple(decisions),
                )
            t_place = n_placed * spawner_action_s + swap_s
            active_window = max(t_active, t_combo)
            cycle_s = max(0.25, spawner_cd_s, t_place + active_window)
            consumer_attacks = active_window * consumer_rate
            total_dmg = (consumer_attacks * consumer_hit * consumer.hit_prob) + (n_placed * sw_per_obj * spawner_hit)
            raw_dps = total_dmg / cycle_s
            cycle_mana = (n_placed * spawner_mana) + (consumer_attacks * consumer.mana_cost)
            cycle_life = (n_placed * spawner_life) + (consumer_attacks * consumer.life_cost)
            decisions.append(decision(
                rule, "shockwaves", obj.skill_name, consumer.name, allowed=True,
                amount=n_placed * sw_per_obj, window_s=active_window, source=source,
                prerequisites={"paid_placement": "established", "combo_per_placement": "established",
                               "shockwave_cooldown": "established", "hit_limit": "established"},
                resources_paid={"mana": cycle_mana, "life": cycle_life, "combo_hits": combo_hits},
            ))
            note = (
                f"shockwave_on_hit: {n_placed}x proxy, {sw_per_obj:.1f} shockwaves/obj "
                f"(cd={sw_cd*1000:.0f}ms, limit={'inf' if consumer.unlimited_bell_hits else obj.hit_limit}), cycle={cycle_s:.2f}s"
            )

    elif mode == "chain_burst" and obj.bolt_interval_s > 0:
        # An object with its own firing interval (Orb of Storms). Interval bolts
        # come from client data. A cast-triggered bolt needs an observed, paid,
        # nearby cast while the object is up. Both share one hit limit.
        n_placed = 1
        limit = float(obj.hit_limit) if obj.hit_limit and obj.hit_limit > 0 else 0.0
        t_place = spawner_action_s + swap_s
        ev = event_evidence
        casts_per_s = consumer_rate * consumer.hit_prob
        observed = bool(
            ev is not None and ev.producer_active and ev.proximity == "established"
            and ev.paid_actions_in_window is not None and ev.paid_actions_in_window > 0
        )
        trigger_part = rule.part("cast_trigger_eligibility")
        can_trigger = observed and trigger_part is not None and trigger_part.supported and limit > 0
        # Window ends at the duration or when the shared limit is spent.
        window = duration_s
        # The bolt that falls on the last moment does not count.
        bolts_in = lambda seconds: max(0, math.ceil(seconds / obj.bolt_interval_s - 1e-9) - 1)
        max_cast = min(float(ev.paid_actions_in_window), casts_per_s * duration_s) if can_trigger else 0.0
        if can_trigger and casts_per_s > 0:
            for k in range(int(limit) + 1):  # k interval bolts before the limit is spent
                need = limit - k
                w = (need / casts_per_s) if need > 0 else k * obj.bolt_interval_s
                if need <= max_cast and w <= duration_s and bolts_in(w) == k:
                    window = w
                    break
        interval_bolts = bolts_in(window)
        if limit > 0:
            interval_bolts = min(interval_bolts, limit)
        elif not limit:
            interval_bolts = 0.0  # No evidenced cap means no evidenced count.
        interval_ok = rule.part_supported("interval_bolts") or not rule.parts
        if not interval_ok:
            interval_bolts = 0.0
        decisions.append(decision(
            rule, "interval_bolts", obj.skill_name, obj.skill_name, allowed=interval_bolts > 0,
            reason="" if interval_bolts > 0 else ("part_not_supported" if not interval_ok else "no_bolt_in_window"),
            amount=interval_bolts, window_s=window, source=source,
            prerequisites=({"paid_placement": "established", "interval": "established", "hit_limit": "established"}
                           if interval_bolts > 0 else {}),
            resources_paid={"mana": spawner_mana},
        ))
        requested = casts_per_s * window
        cast_bolts = 0.0
        if ev is None:
            why_cast, prereq = "proximity_unobserved", {"producer_active": "unknown", "proximity": "unknown", "paid_cast": "unknown"}
        elif not ev.producer_active:
            why_cast, prereq = "producer_not_active", {"producer_active": "missing"}
        elif ev.proximity == "distant":
            why_cast, prereq = "cast_not_nearby", {"producer_active": "established", "proximity": "violated"}
        elif ev.proximity != "established":
            why_cast, prereq = "proximity_unobserved", {"producer_active": "established", "proximity": "unknown"}
        elif not ev.paid_actions_in_window or ev.paid_actions_in_window <= 0:
            why_cast, prereq = "no_paid_cast", {"producer_active": "established", "proximity": "established", "paid_cast": "missing"}
        elif trigger_part is None or not trigger_part.supported:
            why_cast, prereq = "part_not_supported", {}
        elif limit - interval_bolts <= 0:
            why_cast, prereq = "hit_limit_exhausted", {"producer_active": "established", "proximity": "established",
                                                       "paid_cast": "established", "hit_limit": "violated"}
        else:
            cast_bolts = min(limit - interval_bolts, max_cast, requested)
            why_cast, prereq = "", {"producer_active": "established", "proximity": "established",
                                    "paid_cast": "established", "hit_limit": "established"}
        decisions.append(decision(
            rule, "cast_trigger_bolts", obj.skill_name, consumer.name, allowed=cast_bolts > 0,
            reason=why_cast or ("no_cast_in_window" if cast_bolts <= 0 else ""), amount=cast_bolts,
            denied_amount=0.0 if cast_bolts > 0 else min(requested, limit), window_s=window,
            prerequisites=prereq if (cast_bolts > 0 or why_cast) else {}, source=(ev.source if ev else source),
            resources_paid={"mana": cast_bolts * consumer.mana_cost},
        ))
        cycle_s = max(0.25, spawner_cd_s, t_place + window)
        consumer_uses = window * consumer_rate
        total_triggers = interval_bolts + cast_bolts
        total_dmg = (consumer_uses * consumer_hit * consumer.hit_prob) + (total_triggers * spawner_hit)
        raw_dps = total_dmg / cycle_s
        cycle_mana = spawner_mana + (consumer_uses * consumer.mana_cost)
        cycle_life = spawner_life + (consumer_uses * consumer.life_cost)
        note = (
            f"chain_burst: {interval_bolts:.0f} interval + {cast_bolts:.1f} cast bolt(s) "
            f"(limit={limit:.0f}) over {cycle_s:.2f}s"
        )

    elif mode == "chain_burst":
        # Lightning Rod chain-triggered bursts (experimental hypothesis; strictly unpaid when allow_tier2=False).
        # Scale moving-boss rod proximity conservatively when `rods_on_boss` is not supported, respect actual
        # consumer `chains` (conservative 1 when unknown instead of hardcoded 2), and enforce the 100ms
        # Lightning Arrow burst delay cap (<= 10 Hz/rod; 500ms default without LA's override).
        rod_prox_frac = (
            1.0
            if rule.part_supported("rods_on_boss")
            else min(1.0, (max(0.0, eff_blast_r_m) / LIGHTNING_ROD_BOSS_ROAM_RADIUS_M) ** 2)
        )
        n_placed = max(1, int(math.floor(k_overlap * rod_prox_frac)))
        k_overlap = n_placed
        per_rod_triggers = float(obj.hit_limit or 6)
        chains_per_use = max(1, int(consumer.chains)) if int(consumer.chains or 0) > 0 else 1
        has_la_delay_override = (
            "skill_lightning_rod_burst_delay_ms_override_on_damaging_lightning_rod" in set(consumer.stat_ids or ())
            or consumer.name.strip().lower() == "lightning arrow"
        )
        burst_delay_s = LIGHTNING_ARROW_ROD_BURST_DELAY_S if has_la_delay_override else DEFAULT_ROD_BURST_DELAY_S
        max_rate_per_rod = 1.0 / burst_delay_s
        raw_trigger_rate = consumer_rate * consumer.hit_prob * min(n_placed, chains_per_use)
        trigger_rate_total = min(raw_trigger_rate, n_placed * max_rate_per_rod)
        t_exhaust = min(duration_s, (n_placed * per_rod_triggers) / max(0.1, trigger_rate_total))
        t_place = n_placed * spawner_action_s + swap_s
        cycle_s = max(0.25, spawner_cd_s, t_place + t_exhaust)
        consumer_uses = t_exhaust * consumer_rate
        total_triggers = min(n_placed * per_rod_triggers, trigger_rate_total * t_exhaust)
        total_dmg = (consumer_uses * consumer_hit * consumer.hit_prob) + (total_triggers * spawner_hit)
        raw_dps = total_dmg / cycle_s
        cycle_mana = (n_placed * spawner_mana) + (consumer_uses * consumer.mana_cost)
        cycle_life = (n_placed * spawner_life) + (consumer_uses * consumer.life_cost)
        note = (
            f"chain_burst: {n_placed}x proxy (prox={rod_prox_frac:.2f}, chains={chains_per_use}, "
            f"delay={burst_delay_s*1000:.0f}ms), {total_triggers:.1f} bursts over {cycle_s:.2f}s"
        )

    elif mode == "decay_detonation":
        # Tier 2 hypothesis: Herald of Chayula / Dreamer's Wrath on friendly Ice Crystals
        t_spawn = spawner_action_s + expand_delay_s
        t_hits = hits_to_break * consumer_action_s
        cycle_s = max(0.25, spawner_cd_s, t_spawn + t_hits + swap_s)
        decay_per_seg = max(1.0, consumer.decay_on_hit) * hits_to_break * consumer.hit_prob
        payoff_unit = consumer.payoff_per_decay if consumer.payoff_per_decay > 0 else max(1.0, spawner_hit * 0.5)
        decay_blast_dmg = k_overlap * decay_per_seg * payoff_unit
        total_dmg = (consumer_hit * hits_to_break * consumer.hit_prob) + decay_blast_dmg
        raw_dps = total_dmg / cycle_s
        cycle_mana = spawner_mana + hits_to_break * consumer.mana_cost
        cycle_life = spawner_life + hits_to_break * consumer.life_cost
        note = (
            f"decay_detonation (T2): k={k_overlap}/{n_spawned} overlap, "
            f"{hits_to_break} hit(s) before HP break ({obj.object_hp or 0:.0f} HP), cycle={cycle_s:.2f}s"
        )

    elif mode == "overkill_splash":
        # Tier 2 hypothesis: Trampletoe / Herald of Ash overkill splash off friendly crystal HP
        t_spawn = spawner_action_s + expand_delay_s
        t_break = hits_to_break * consumer_action_s
        cycle_s = max(0.25, spawner_cd_s, t_spawn + t_break + swap_s)
        obj_hp = float(obj.object_hp or 0.0)
        overkill = max(0.0, consumer_hit - obj_hp)
        splash_frac = consumer.overkill_splash_frac if consumer.overkill_splash_frac > 0 else 0.30
        splash_dmg = k_overlap * splash_frac * overkill
        total_dmg = (consumer_hit * hits_to_break * consumer.hit_prob) + splash_dmg
        raw_dps = total_dmg / cycle_s
        cycle_mana = spawner_mana + hits_to_break * consumer.mana_cost
        cycle_life = spawner_life + hits_to_break * consumer.life_cost
        note = (
            f"overkill_splash (T2): k={k_overlap}/{n_spawned}, overkill={overkill:.0f} "
            f"(obj_hp={obj_hp:.0f}), splash={splash_frac*100:.0f}%, cycle={cycle_s:.2f}s"
        )

    elif mode in ("ailment_consume", "proxy_cull_stun", "projectile_bounce", "debuff_feed"):
        # Generic Tier 2 proxy multiplier bounded by spawner CD + overlap + consumer cast time
        t_spawn = (0.0 if obj.repeat_interval_s > 0 else spawner_action_s + expand_delay_s)
        payoff_s = consumer_action_s
        cycle_s = max(0.25, spawner_cd_s, obj.repeat_interval_s, t_spawn + payoff_s + swap_s)
        extra_hit = (k_overlap * consumer_hit) if mode != "debuff_feed" else (consumer_hit * 2.0)
        raw_dps = (consumer_hit + extra_hit) / cycle_s
        cycle_mana = (0.0 if obj.repeat_interval_s > 0 else spawner_mana) + consumer.mana_cost
        cycle_life = (0.0 if obj.repeat_interval_s > 0 else spawner_life) + consumer.life_cost
        note = f"{mode} (T2): k={k_overlap}/{n_spawned}, cycle={cycle_s:.2f}s"

    else:
        return ProxyRotationResult(
            active=False,
            tier=tier,
            status=status,
            rule_id=resolved_id,
            blocked_reason=f"unsupported_mode:{mode}",
            producer_name=obj.skill_name,
            consumer_name=consumer.name,
            solo_baseline_dps=round(solo_dps, 2),
            realized_dps=round(solo_dps, 2),
            bonus_dps=0.0,
            dps_lift=1.0,
            verification_questions=questions,
        )

    # 6. Apply sustained 60s Mana throttle
    eta_mana = _compute_mana_throttle(
        cycle_mana,
        cycle_s,
        stats=stats,
        mana_pool=mana_pool,
        mana_regen=mana_regen,
    )
    realized_dps = raw_dps * eta_mana
    bonus_dps = max(0.0, realized_dps - solo_dps)
    lift = (realized_dps / solo_dps) if solo_dps > 1e-6 else (1.0 if realized_dps <= 0 else float("inf"))
    # Every mode ends with the score delta it applied, so `reconcile(decisions, bonus_dps)` holds for
    # all of them. Only a verified rule's delta is allowed. An explored hypothesis is recorded as denied.
    earns = bool(rule.is_verified)
    decisions.append(decision(
        rule, "bonus_dps", obj.skill_name, consumer.name, allowed=earns, reason="" if earns else "rule_unverified",
        amount=bonus_dps, denied_amount=0.0 if earns else bonus_dps, unit="dps", window_s=cycle_s, source=source,
        prerequisites={"registry_status": "established" if earns else "missing"},
        resources_paid={"mana": cycle_mana, "life": cycle_life},
    ))

    return ProxyRotationResult(
        active=True,
        tier=tier,
        status=status,
        rule_id=resolved_id,
        producer_name=obj.skill_name,
        consumer_name=consumer.name,
        solo_baseline_dps=round(solo_dps, 2),
        realized_dps=round(realized_dps, 2),
        bonus_dps=round(bonus_dps, 2),
        dps_lift=round(lift, 4) if math.isfinite(lift) else 0.0,
        n_spawned=n_spawned,
        k_overlap=k_overlap,
        hits_to_break=hits_to_break,
        cycle_seconds=round(cycle_s, 4),
        cycle_mana=round(cycle_mana, 2),
        cycle_life=round(cycle_life, 2),
        mana_throttle_mult=round(eta_mana, 4),
        effective_blast_radius_m=round(eff_blast_r_m, 3),
        note=note,
        verification_questions=questions,
        decisions=tuple(decisions),
        details={
            "mode": mode,
            "spawner_action_s": round(spawner_action_s, 3),
            "spawner_cd_s": round(spawner_cd_s, 3),
            "consumer_rate": round(consumer_rate, 3),
            "wall_length_m": wall_len_m,
            "spacing_m": spacing_m,
            "object_hp": obj.object_hp,
            "hit_limit": obj.hit_limit,
        },
    )
