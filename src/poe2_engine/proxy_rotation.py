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

from poe2_engine.mechanic_primitives import (
    DestructibleObjectSpec,
    InteractionRegistry,
    VerifiedInteraction,
    classify_interaction_tier,
    load_verified_interactions,
)

WEAPON_SWAP_SECONDS = 0.18
DEFAULT_BOSS_HITBOX_RADIUS_M = 0.70
SUSTAINED_HORIZON_SECONDS = 60.0


@dataclass(frozen=True)
class ProxyActor:
    """Normalized combat stats for either the object spawner or the triggering consumer."""

    name: str
    average_hit: float = 0.0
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


def proxy_actor_from_witness(
    witness: Any,
    *,
    geo: Any = None,
    tags: tuple[str, ...] = (),
    stat_ids: tuple[str, ...] = (),
    destroy_on_hit: bool = False,
    unlimited_bell_hits: bool = False,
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
    return ProxyActor(
        name=str(getattr(witness, "gem_name", "") or ""),
        average_hit=avg_hit,
        own_dps=own_dps,
        speed=spd,
        cooldown_s=cd_s,
        mana_cost=float(getattr(witness, "mana_cost", 0.0) or 0.0),
        life_cost=float(getattr(witness, "life_cost", 0.0) or 0.0),
        hit_chance_pct=float(getattr(witness, "hit_chance", 100.0) or 100.0),
        blast_radius_m=radius_m,
        aoe_mod=aoe_mod,
        weapon_set=int(getattr(witness, "weapon_set", 1) or 1),
        decay_on_hit=float(getattr(witness, "decay_on_hit", 0.0) or 0.0),
        unlimited_bell_hits=unlimited_bell_hits,
        destroy_on_hit=destroy_on_hit,
        tags=tags,
        stat_ids=stat_ids,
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
        pool = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or getattr(stats, "mana", 0.0) or 0.0))
        rec = (
            max(0.0, float(getattr(stats, "mana_regen", 0.0) or 0.0))
            + max(0.0, float(getattr(stats, "mana_leech_rate", 0.0) or 0.0))
            + max(0.0, float(getattr(stats, "mana_on_hit_rate", 0.0) or 0.0))
        )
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
        # Clustered objects (bells, pillars, spikes, lightning rods) placed around the boss
        cluster_r = max(0.6, d * 0.75)
        if r_eff >= cluster_r:
            geo_cap = n_spawned
        else:
            geo_cap = max(1, int(math.floor(n_spawned * (r_eff / cluster_r) ** 2)))
    return max(1, min(n_spawned, geo_cap, max_rule_overlap))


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
    """
    solo_dps = max(0.0, float(consumer.own_dps or (consumer.average_hit * consumer.effective_rate)))

    # 1. Resolve interaction tier via verified_interactions.json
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
            consumer_stats=set(consumer.stat_ids),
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

    # 4. Object HP & hit-limit cap
    consumer_hit = max(0.0, float(consumer.average_hit or (solo_dps / consumer_rate)))
    spawner_hit = max(
        0.0,
        float(
            payoff_hit_override
            if payoff_hit_override is not None
            else (spawner.average_hit or (spawner.own_dps * spawner_action_s))
        ),
    )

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

    swap_s = (2.0 * WEAPON_SWAP_SECONDS) if (spawner.weapon_set != consumer.weapon_set and spawner.weapon_set > 0 and consumer.weapon_set > 0) else 0.0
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
        t_spawn = spawner_action_s + expand_delay_s
        t_break = hits_to_break * consumer_action_s
        cycle_s = max(0.20, spawner_cd_s, t_spawn + t_break + swap_s)
        total_dmg = (k_overlap * spawner_hit) + (consumer_hit * hits_to_break * consumer.hit_prob)
        raw_dps = total_dmg / cycle_s
        cycle_mana = spawner_mana + hits_to_break * consumer.mana_cost
        cycle_life = spawner_life + hits_to_break * consumer.life_cost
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
            per_obj_rate = min(consumer_rate * consumer.hit_prob, 1.0 / sw_cd)
            max_sw_in_dur = per_obj_rate * duration_s
            if consumer.unlimited_bell_hits or obj.hit_limit is None or obj.hit_limit <= 0:
                sw_per_obj = max_sw_in_dur
            else:
                sw_per_obj = min(float(obj.hit_limit), max_sw_in_dur)
            t_active = min(duration_s, sw_per_obj / max(1e-6, per_obj_rate))
            t_combo = (obj.required_combo / max(0.25, consumer_rate * consumer.hit_prob)) if obj.required_combo > 0 else 0.0
            n_placed = k_overlap
            t_place = n_placed * spawner_action_s + swap_s
            active_window = max(t_active, t_combo)
            cycle_s = max(0.25, spawner_cd_s, t_place + active_window)
            consumer_attacks = active_window * consumer_rate
            total_dmg = (consumer_attacks * consumer_hit * consumer.hit_prob) + (n_placed * sw_per_obj * spawner_hit)
            raw_dps = total_dmg / cycle_s
            cycle_mana = (n_placed * spawner_mana) + (consumer_attacks * consumer.mana_cost)
            cycle_life = (n_placed * spawner_life) + (consumer_attacks * consumer.life_cost)
            note = (
                f"shockwave_on_hit: {n_placed}x proxy, {sw_per_obj:.1f} shockwaves/obj "
                f"(cd={sw_cd*1000:.0f}ms, limit={'inf' if consumer.unlimited_bell_hits else obj.hit_limit}), cycle={cycle_s:.2f}s"
            )

    elif mode == "chain_burst":
        # Lightning Rod / Orb of Storms chain-triggered bursts
        n_placed = k_overlap
        per_rod_triggers = float(obj.hit_limit or 6)
        chains_per_use = max(1, consumer.chains or 2)
        trigger_rate_total = consumer_rate * consumer.hit_prob * min(n_placed, chains_per_use)
        t_exhaust = min(duration_s, (n_placed * per_rod_triggers) / max(0.1, trigger_rate_total))
        t_place = n_placed * spawner_action_s + swap_s
        cycle_s = max(0.25, spawner_cd_s, t_place + t_exhaust)
        consumer_uses = t_exhaust * consumer_rate
        total_triggers = min(n_placed * per_rod_triggers, trigger_rate_total * t_exhaust)
        total_dmg = (consumer_uses * consumer_hit * consumer.hit_prob) + (total_triggers * spawner_hit)
        raw_dps = total_dmg / cycle_s
        cycle_mana = (n_placed * spawner_mana) + (consumer_uses * consumer.mana_cost)
        cycle_life = (n_placed * spawner_life) + (consumer_uses * consumer.life_cost)
        note = f"chain_burst: {n_placed}x proxy, {total_triggers:.1f} bursts over {cycle_s:.2f}s"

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
