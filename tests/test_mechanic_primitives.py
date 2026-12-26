"""Unit and integration tests for Phase 3 mechanic primitives, 3-tier gating, proxy pricer, and hypothesis CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from poe2_engine.mechanic_primitives import (
    DestructibleObjectSpec,
    InteractionRegistry,
    classify_interaction_tier,
    default_game_sqlite_path,
    extract_mechanic_primitives,
    load_verified_interactions,
)
from poe2_engine.proxy_rotation import (
    ProxyActor,
    compute_spatial_overlap,
    price_proxy_rotation,
    proxy_actor_from_witness,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HAS_GAME_SQLITE = default_game_sqlite_path() is not None


def _make_frost_wall_obj() -> DestructibleObjectSpec:
    return DestructibleObjectSpec(
        skill_name="Frost Wall",
        granted_effect_id="FrostWallPlayer",
        object_kind="ice_crystal",
        max_active=1,
        per_cast_count=None,
        wall_length_m=5.6,
        object_hp=12714.0,
        hit_limit=None,
        shockwave_cd_s=0.0,
        ailment_threshold=None,
        blast_radius_m=2.0,
        secondary_radius_m=2.8,
        duration_s=8.0,
        cast_time_s=0.8,
        cooldown_s=3.0,
        mana_cost=79.0,
        expand_delay_s=0.15,
        tags=("spell", "cold", "aoe", "duration", "wall"),
        skill_types=("Wall", "IceCrystal"),
        stat_ids=("frost_wall_maximum_life", "wall_maximum_length", "is_ice_crystal_explosion"),
    )


def _make_shield_wall_obj() -> DestructibleObjectSpec:
    return DestructibleObjectSpec(
        skill_name="Shield Wall",
        granted_effect_id="ShieldWallPlayer",
        object_kind="barricade_wall",
        max_active=2,
        per_cast_count=None,
        wall_length_m=7.0,
        object_hp=12714.0,
        hit_limit=None,
        shockwave_cd_s=0.0,
        ailment_threshold=None,
        blast_radius_m=4.0,
        secondary_radius_m=1.4,
        duration_s=6.0,
        cast_time_s=1.0,
        cooldown_s=0.0,
        mana_cost=92.0,
        expand_delay_s=0.04,
        tags=("attack", "melee", "aoe", "duration", "wall"),
        skill_types=("Wall", "ShieldSkill"),
        stat_ids=("is_shield_barricade_segment", "shield_wall_maximum_life", "wall_maximum_length"),
    )


def _make_tempest_bell_obj() -> DestructibleObjectSpec:
    return DestructibleObjectSpec(
        skill_name="Tempest Bell",
        granted_effect_id="TempestBellPlayer",
        object_kind="bell_anvil",
        max_active=3,
        per_cast_count=1,
        wall_length_m=None,
        object_hp=None,
        hit_limit=10,
        shockwave_cd_s=0.3,
        ailment_threshold=6357.0,
        blast_radius_m=2.6,
        secondary_radius_m=0.0,
        duration_s=6.0,
        cast_time_s=1.0,
        cooldown_s=0.5,
        mana_cost=98.0,
        expand_delay_s=0.0,
        required_combo=4,
        tags=("attack", "melee", "aoe", "slam", "strike"),
        skill_types=("IsTempestBell", "ComboStacking"),
        stat_ids=("is_bell_skill", "bell_hit_limit", "bell_shockwave_cooldown_ms", "base_number_of_tempest_bells_allowed"),
    )


def _make_hollow_focus_obj() -> DestructibleObjectSpec:
    return DestructibleObjectSpec(
        skill_name="Hollow Focus",
        granted_effect_id="HollowFocusPlayer",
        object_kind="bell_anvil",
        max_active=3,
        per_cast_count=1,
        wall_length_m=None,
        object_hp=None,
        hit_limit=1,
        shockwave_cd_s=0.3,
        ailment_threshold=None,
        blast_radius_m=2.3,
        secondary_radius_m=3.0,
        duration_s=21.0,
        cast_time_s=1.0,
        cooldown_s=0.0,
        mana_cost=0.0,
        expand_delay_s=0.0,
        repeat_interval_s=2.05,
        can_be_culled=True,
        always_primed_for_stun=True,
        always_crit_target=True,
        tags=("attack", "aoe", "persistent"),
        skill_types=("OngoingSkill",),
        stat_ids=("is_bell_skill", "bell_hit_limit", "spectral_bells_maximum_active_bells"),
    )


# ---------------------------------------------------------------------------
# 1. Registry Schema & Classification Tests
# ---------------------------------------------------------------------------


def test_verified_interactions_schema_and_tiers():
    reg = load_verified_interactions()
    assert reg.schema_version == 1
    assert len(reg.verified()) >= 6
    assert len(reg.hypotheses()) >= 6
    assert len(reg.disproved()) >= 1

    # Every Tier 2 hypothesis must carry 1-2 concrete verification questions
    for h in reg.hypotheses():
        assert h.tier == 2
        assert 1 <= len(h.verification_questions) <= 2

    # Key known classifications
    t1, r1 = classify_interaction_tier("Shield Wall", "Sunder", reg, consumer_tags={"slam", "attack"})
    assert t1 == 1 and r1 is not None and r1.id == "shield_wall_slam_shatter"

    t2, r2 = classify_interaction_tier("Frost Wall", "Herald of Chayula", reg)
    assert t2 == 2 and r2 is not None and r2.id == "frost_wall_friendly_hit_herald_of_chayula_decay"

    t3, r3 = classify_interaction_tier("Shield Wall", "Sunder", reg, rule_id="shield_wall_multi_segment_shotgun")
    assert t3 == 3 and r3 is not None and r3.is_disproved

    tu, ru = classify_interaction_tier("Frost Wall", "Fireball", reg)
    assert tu == 3 and ru is None


# ---------------------------------------------------------------------------
# 2. Strict Tier 1 / Tier 2 / Tier 3 Gating Controls
# ---------------------------------------------------------------------------


def test_tier2_frost_wall_herald_of_chayula_gets_zero_credit_in_normal_mode():
    """Negative control: Tier 2 hypothesis MUST return 0 DPS credit when allow_tier2=False."""
    reg = load_verified_interactions()
    fw = _make_frost_wall_obj()
    spawner = ProxyActor(name="Frost Wall", average_hit=40_000.0, speed=1.25, cooldown_s=3.0, mana_cost=79.0)
    consumer = ProxyActor(
        name="Herald of Chayula",
        average_hit=30_000.0,
        own_dps=90_000.0,
        speed=3.0,
        mana_cost=30.0,
        blast_radius_m=2.0,
        decay_on_hit=2.0,
        payoff_per_decay=60_000.0,
    )

    # Normal training / export path: allow_tier2=False (default)
    blocked = price_proxy_rotation(fw, spawner, consumer, registry=reg)
    assert blocked.active is False
    assert blocked.tier == 2
    assert blocked.status == "unverified_hypothesis"
    assert blocked.rule_id == "frost_wall_friendly_hit_herald_of_chayula_decay"
    assert blocked.blocked_reason == "tier2_unverified_hypothesis"
    assert blocked.bonus_dps == 0.0
    assert blocked.realized_dps == 90_000.0
    assert blocked.dps_lift == 1.0
    assert len(blocked.verification_questions) == 2

    # Hypothesis CLI path: allow_tier2=True unlocks bounded pricing
    hyp = price_proxy_rotation(fw, spawner, consumer, registry=reg, allow_tier2=True)
    assert hyp.active is True
    assert hyp.tier == 2
    assert hyp.n_spawned == 6  # floor(5.6 / 0.9)
    assert hyp.k_overlap >= 2
    # 30,000 hit > 12,714 crystal HP -> breaks in 1 hit!
    assert hyp.hits_to_break == 1
    assert hyp.cycle_seconds >= 3.0  # bounded by Frost Wall 3.0s cooldown
    assert hyp.bonus_dps > 0.0


def test_flipping_test_copy_to_verified_unlocks_bounded_hp_capped_pricing():
    """Positive control: flipping a test copy of Frost Wall + Herald of Chayula to `verified` unlocks Tier 1 pricing."""
    reg = load_verified_interactions()
    orig = reg.get("frost_wall_friendly_hit_herald_of_chayula_decay")
    assert orig is not None
    promoted = replace(orig, status="verified")
    test_reg = InteractionRegistry(
        schema_version=reg.schema_version,
        game_patch=reg.game_patch,
        interactions=tuple(promoted if it.id == orig.id else it for it in reg.interactions),
        by_id={**reg.by_id, orig.id: promoted},
    )

    fw = _make_frost_wall_obj()
    spawner = ProxyActor(name="Frost Wall", average_hit=40_000.0, speed=1.25, cooldown_s=3.0, mana_cost=79.0)
    # 4,000 hit vs 12,714 crystal HP -> takes ceil(12714 / 4000) = 4 hits to break!
    consumer = ProxyActor(
        name="Herald of Chayula",
        average_hit=4_000.0,
        own_dps=20_000.0,
        speed=5.0,
        mana_cost=15.0,
        blast_radius_m=2.0,
        decay_on_hit=1.0,
        payoff_per_decay=25_000.0,
    )

    res = price_proxy_rotation(fw, spawner, consumer, registry=test_reg, allow_tier2=False)
    assert res.active is True
    assert res.tier == 1
    assert res.hits_to_break == 4
    assert res.cycle_seconds >= 3.0
    assert res.bonus_dps > 0.0
    assert res.cycle_mana == pytest.approx(79.0 + 4 * 15.0)


def test_disproved_and_unknown_always_zero_even_with_allow_tier2():
    """Negative control: `disproved` and Tier 3 unknown rules NEVER grant DPS credit."""
    reg = load_verified_interactions()
    sw = _make_shield_wall_obj()
    spawner = ProxyActor(name="Shield Wall", average_hit=120_000.0, speed=1.0, mana_cost=92.0)
    consumer = ProxyActor(name="Sunder", average_hit=80_000.0, own_dps=80_000.0, speed=1.0, tags=("slam",))

    disproved = price_proxy_rotation(
        sw, spawner, consumer, registry=reg, rule_id="shield_wall_multi_segment_shotgun", allow_tier2=True
    )
    assert disproved.active is False
    assert disproved.tier == 3
    assert disproved.status == "disproved"
    assert disproved.bonus_dps == 0.0
    assert disproved.realized_dps == 80_000.0

    fw = _make_frost_wall_obj()
    unknown_c = ProxyActor(name="Fireball", average_hit=50_000.0, own_dps=100_000.0, speed=2.0)
    unknown = price_proxy_rotation(fw, spawner, unknown_c, registry=reg, allow_tier2=True)
    assert unknown.active is False
    assert unknown.tier == 3
    assert unknown.status == "unknown"
    assert unknown.bonus_dps == 0.0


def test_frost_wall_overkill_disproved_blocked_even_with_allow_tier2():
    """Regression: frost_wall_overkill_trampletoe_herald_of_ash is disproved (Tier 3) and must
    always return blocked_reason='disproved_interaction' and 0.0 bonus DPS even with allow_tier2=True."""
    reg = load_verified_interactions()
    rule = reg.get("frost_wall_overkill_trampletoe_herald_of_ash")
    assert rule is not None and rule.is_disproved and rule.tier == 3
    assert rule.pricing_constraints.counts_as_killing_blow is False
    assert rule.verification_questions == ()
    assert (rule.validation or {}).get("level") == "against"

    fw = _make_frost_wall_obj()
    grim_pillars = replace(
        fw,
        skill_name="Grim Pillars",
        granted_effect_id="GrimPillarsPlayer",
        object_hp=9536.0,
    )
    cases = [
        (fw, ProxyActor(name="Frost Wall", average_hit=40_000.0, speed=1.25, cooldown_s=3.0),
         ProxyActor(name="Trampletoe", average_hit=250_000.0, own_dps=100_000.0, speed=2.0)),
        (fw, ProxyActor(name="Frost Wall", average_hit=40_000.0, speed=1.25, cooldown_s=3.0),
         ProxyActor(name="Herald of Ash", average_hit=250_000.0, own_dps=100_000.0, speed=2.0)),
        (grim_pillars, ProxyActor(name="Grim Pillars", average_hit=35_000.0, speed=1.25, cooldown_s=3.0),
         ProxyActor(name="Trampletoe", average_hit=250_000.0, own_dps=100_000.0, speed=2.0)),
    ]
    for obj, spawner, consumer in cases:
        res = price_proxy_rotation(
            obj, spawner, consumer, registry=reg,
            rule_id="frost_wall_overkill_trampletoe_herald_of_ash", allow_tier2=True,
        )
        assert res.active is False, (obj.skill_name, consumer.name)
        assert res.tier == 3
        assert res.status == "disproved"
        assert res.blocked_reason == "disproved_interaction"
        assert res.bonus_dps == 0.0
        assert res.realized_dps == consumer.own_dps
        # Also verify endpoint auto-resolution (without explicit rule_id) returns Tier 3 / disproved
        auto = price_proxy_rotation(obj, spawner, consumer, registry=reg, allow_tier2=True)
        assert auto.active is False and auto.tier == 3 and auto.bonus_dps == 0.0
        assert auto.blocked_reason == "disproved_interaction"


def test_flipped_disproved_rule_never_falls_through_to_tier2():
    """Regression: flipping a rule to `disproved` must return tier=3/disproved and never fall through to Tier 2."""
    reg = load_verified_interactions()
    orig = reg.get("frost_wall_friendly_hit_herald_of_chayula_decay")
    assert orig is not None
    disproved_rule = replace(orig, status="disproved")
    test_reg = InteractionRegistry(
        schema_version=reg.schema_version,
        game_patch=reg.game_patch,
        interactions=tuple(disproved_rule if it.id == orig.id else it for it in reg.interactions),
        by_id={**reg.by_id, orig.id: disproved_rule},
    )

    tier, matched = classify_interaction_tier(
        "Frost Wall",
        "Herald of Chayula",
        registry=test_reg,
        consumer_tags={"attack", "area"},
    )
    assert tier == 3
    assert matched is not None
    assert matched.id == orig.id
    assert matched.status == "disproved"

    fw = _make_frost_wall_obj()
    spawner = ProxyActor(name="Frost Wall", average_hit=40_000.0, speed=1.25, cooldown_s=3.0)
    consumer = ProxyActor(
        name="Herald of Chayula",
        average_hit=30_000.0,
        own_dps=90_000.0,
        speed=3.0,
        tags=("attack", "area"),
        decay_on_hit=2.0,
        payoff_per_decay=60_000.0,
    )
    res = price_proxy_rotation(fw, spawner, consumer, registry=test_reg, allow_tier2=True)
    assert res.active is False
    assert res.tier == 3
    assert res.status == "disproved"
    assert res.rule_id == orig.id
    assert res.bonus_dps == 0.0


def test_proxy_actor_from_witness_no_aoe_double_scaling():
    """Regression: already-scaled geo.radius_m / witness.area_radius must never be multiplied by sqrt(aoe_mod) again."""
    reg = load_verified_interactions()
    fw = _make_frost_wall_obj()
    witness = SimpleNamespace(
        gem_name="Frost Wall",
        speed=1.25,
        own_dps=50_000.0,
        average_damage=40_000.0,
        area_radius=26.0,  # already scaled 2.6m (aoe_mod=1.69)
        cooldown=3.0,
        mana_cost=79.0,
        life_cost=0.0,
        hit_chance=100.0,
        weapon_set=1,
        decay_on_hit=0.0,
    )
    geo = SimpleNamespace(radius_m=2.6, aoe_mod=1.69, attack_rate=1.25, cooldown_s=3.0)
    spawner = proxy_actor_from_witness(witness, geo=geo)
    assert spawner.blast_radius_m == pytest.approx(2.6)
    assert spawner.aoe_mod == pytest.approx(1.0)

    consumer = ProxyActor(
        name="Fragmentation Rounds",
        average_hit=50_000.0,
        own_dps=100_000.0,
        speed=2.0,
        destroy_on_hit=True,
        stat_ids=("destroy_frost_wall_segment_on_hit",),
    )
    res = price_proxy_rotation(fw, spawner, consumer, registry=reg, allow_tier2=True)
    assert res.active is True
    # Must stay 2.6m, NOT 2.6 * sqrt(1.69) = 3.38m
    assert res.effective_blast_radius_m == pytest.approx(2.6, rel=1e-3)

    # Also verify consumer_geo.radius_m takes precedence without double-scaling on consumer-driven modes
    chayula = ProxyActor(
        name="Herald of Chayula",
        average_hit=30_000.0,
        own_dps=90_000.0,
        speed=3.0,
        blast_radius_m=2.0,
        aoe_mod=1.69,
        decay_on_hit=1.0,
        payoff_per_decay=50_000.0,
    )
    c_geo = SimpleNamespace(radius_m=2.6, aoe_mod=1.69, attack_rate=3.0, cooldown_s=0.0)
    res_c = price_proxy_rotation(fw, spawner, chayula, registry=reg, allow_tier2=True, consumer_geo=c_geo)
    assert res_c.active is True
    assert res_c.effective_blast_radius_m == pytest.approx(2.6, rel=1e-3)


def test_consumer_geo_preserves_cooldown_and_effective_action_time():
    """Regression: passing consumer_geo must honor cooldown_s and effective_action_time_s (no cycle collapse)."""
    reg = load_verified_interactions()
    sw = _make_shield_wall_obj()
    spawner = ProxyActor(name="Shield Wall", average_hit=200_000.0, speed=1.0, mana_cost=92.0)

    # Case A: Warcry with cooldown_s=4.0 on actor and 8.0s on consumer_geo
    warcry = ProxyActor(name="Seismic Cry", average_hit=0.0, own_dps=0.0, speed=1.25, cooldown_s=4.0, tags=("warcry",))
    warcry_geo = SimpleNamespace(attack_rate=1.25, cooldown_s=8.0, radius_m=3.5)
    res_wc = price_proxy_rotation(sw, spawner, warcry, registry=reg, allow_tier2=False, consumer_geo=warcry_geo)
    assert res_wc.active is True
    assert res_wc.cycle_seconds >= 8.0

    # Case B: Travel / charge slam (Stampede-like) whose effective_action_time_s > 1/attack_rate
    charge_slam = ProxyActor(name="Stampede", average_hit=100_000.0, own_dps=189_000.0, speed=1.89, tags=("slam",))
    charge_geo = SimpleNamespace(
        attack_rate=1.89,
        cooldown_s=0.0,
        radius_m=3.2,
        effective_action_time_s=lambda move_speed_mod=1.0: 1.45 / max(0.5, move_speed_mod),
    )
    res_ch = price_proxy_rotation(sw, spawner, charge_slam, registry=reg, allow_tier2=False, consumer_geo=charge_geo)
    assert res_ch.active is True
    assert res_ch.cycle_seconds == pytest.approx(1.0 + 0.04 + 1.45, rel=1e-3)


# ---------------------------------------------------------------------------
# 3. Tier 1 Physical Bounds (Shield Wall, Tempest Bell, Hollow Focus, Mana)
# ---------------------------------------------------------------------------


def test_tier1_shield_wall_shatter_strictly_capped_at_one_overlap_and_mana_throttled():
    reg = load_verified_interactions()
    sw = _make_shield_wall_obj()
    spawner = ProxyActor(name="Shield Wall", average_hit=200_000.0, speed=1.2, mana_cost=92.0, aoe_mod=2.5)
    consumer = ProxyActor(name="Sunder", average_hit=90_000.0, own_dps=90_000.0, speed=1.0, mana_cost=55.0, tags=("slam",))

    res = price_proxy_rotation(sw, spawner, consumer, registry=reg, allow_tier2=False, mana_pool=1200.0, mana_regen=120.0)
    assert res.active is True
    assert res.tier == 1
    assert res.rule_id == "shield_wall_slam_shatter"
    # GGG 0.3.0: strictly 1 hit per enemy even with huge AoE & 7.0m wall length
    assert res.k_overlap == 1
    assert res.hits_to_break == 1
    # Cycle = 1/1.2 + 0.04 + 1/1.0 = 1.8733s
    assert res.cycle_seconds == pytest.approx(1.0 / 1.2 + 0.04 + 1.0, rel=1e-3)
    assert res.mana_throttle_mult == 1.0
    assert res.realized_dps == pytest.approx((200_000.0 + 90_000.0) / res.cycle_seconds, rel=1e-3)

    # Low mana regen must throttle the realized DPS
    starved = price_proxy_rotation(sw, spawner, consumer, registry=reg, allow_tier2=False, mana_pool=300.0, mana_regen=15.0)
    assert starved.mana_throttle_mult < 0.5
    assert starved.realized_dps < res.realized_dps * 0.5


def test_ice_nova_breaks_a_frost_wall_for_one_crystal():
    reg, wall = load_verified_interactions(), _make_frost_wall_obj()
    spawner = ProxyActor(name="Frost Wall", average_hit=100_000.0, speed=1.25, cooldown_s=3.0, mana_cost=79.0, aoe_mod=2.5)
    nova = lambda name, hit=50_000.0: ProxyActor(name=name, average_hit=hit, own_dps=2 * hit, speed=2.0, mana_cost=40.0,
                                                 tags=("spell", "area", "cold"))
    paid = price_proxy_rotation(wall, spawner, nova("Ice Nova"), registry=reg)
    assert (paid.rule_id, paid.active, paid.k_overlap) == ("frost_wall_multi_segment_overlap", True, 1), "never the whole wall"
    # Three seconds hold one wall (0.8 s and 0.15 s to unfold) and novas for the rest, of which the first breaks it.
    assert paid.realized_dps == pytest.approx((100_000.0 + 50_000.0 * (3.0 - 0.95) * 2.0) / 3.0, rel=1e-3)
    assert price_proxy_rotation(wall, replace(spawner, speed=1 / 3), nova("Ice Nova"), registry=reg).realized_dps == (
        paid.realized_dps), "its rate per second is that of the cooldown, the cast is as short as before"
    weak = price_proxy_rotation(wall, spawner, nova("Ice Nova", 5_000.0), registry=reg)
    assert weak.hits_to_break == 3, "a crystal has 12,714 Life"
    # Seen on film with Ice Nova only.
    for other in ("Comet", "Snap", "Firestorm"):
        assert price_proxy_rotation(wall, spawner, nova(other), registry=reg).bonus_dps == 0.0, other


def test_the_player_goes_on_attacking_until_the_next_object_can_be_placed():
    reg, sw = load_verified_interactions(), _make_shield_wall_obj()
    consumer = ProxyActor(name="Sunder", average_hit=90_000.0, own_dps=90_000.0, speed=1.0, mana_cost=55.0, tags=("slam",))
    wall = lambda cooldown: ProxyActor(name="Shield Wall", average_hit=200_000.0, speed=1.2, mana_cost=92.0, aoe_mod=2.5,
                                       cooldown_s=cooldown)
    price = lambda cooldown, **pool: price_proxy_rotation(sw, wall(cooldown), consumer, registry=reg, **pool)
    free, waits = price(0.0), price(5.0)
    assert waits.cycle_seconds == pytest.approx(5.0) and free.cycle_seconds == pytest.approx(1.8733, rel=1e-3)
    slams = 1 + 5.0 - free.cycle_seconds
    assert waits.realized_dps == pytest.approx((200_000.0 + slams * 90_000.0) / 5.0, rel=1e-3)
    assert consumer.own_dps < waits.realized_dps < free.realized_dps, "a longer cooldown never helps"
    # The slams in between cost their Mana as well.
    assert price(5.0, mana_pool=300.0, mana_regen=15.0).mana_throttle_mult < 0.6


def test_tier1_tempest_bell_respects_300ms_cd_hit_limit_and_akos_answer():
    reg = load_verified_interactions()
    bell = _make_tempest_bell_obj()
    spawner = ProxyActor(name="Tempest Bell", average_hit=60_000.0, speed=1.5, cooldown_s=0.5, mana_cost=98.0)

    # Very fast attacker (10 hits/sec): shockwaves STILL capped at 1/0.30s = 3.333/s per bell and 10 hits max!
    fast_striker = ProxyActor(
        name="Tempest Flurry",
        average_hit=15_000.0,
        own_dps=150_000.0,
        speed=10.0,
        mana_cost=12.0,
        tags=("attack", "strike"),
    )
    res_capped = price_proxy_rotation(bell, spawner, fast_striker, registry=reg, allow_tier2=False)
    assert res_capped.active is True
    assert res_capped.tier == 1
    assert res_capped.rule_id == "tempest_bell_strike_shockwave"
    # 10 hits at 3.333/s = 3.0s active window + 1/1.5s placement = 3.667s cycle
    assert res_capped.cycle_seconds == pytest.approx(1.0 / 1.5 + 3.0, rel=1e-2)
    assert res_capped.bonus_dps > 0.0

    # With Ako's Answer (`unlimited_bell_hits=True`): lasts full 6.0s duration (20 shockwaves at 300ms CD)
    akos_striker = replace(fast_striker, unlimited_bell_hits=True)
    res_akos = price_proxy_rotation(bell, spawner, akos_striker, registry=reg, allow_tier2=False)
    assert res_akos.active is True
    assert res_akos.cycle_seconds == pytest.approx(1.0 / 1.5 + 6.0, rel=1e-2)
    # Fewer placements per second -> higher realized DPS than 10-hit-capped bell
    assert res_akos.realized_dps > res_capped.realized_dps


def test_hollow_focus_waits_for_its_rule_and_is_bound_by_the_spawn_rate():
    reg = load_verified_interactions()
    hf = _make_hollow_focus_obj()
    spawner = ProxyActor(name="Hollow Focus", average_hit=100_000.0, speed=1.0, mana_cost=0.0)
    striker = ProxyActor(name="Tempest Flurry", average_hit=20_000.0, own_dps=100_000.0, speed=5.0, tags=("attack", "strike"))

    assert price_proxy_rotation(hf, spawner, striker, registry=reg, allow_tier2=False).bonus_dps == 0.0
    res = price_proxy_rotation(hf, spawner, striker, registry=reg, allow_tier2=True)
    assert res.active is True
    assert res.tier == 2
    assert res.hits_to_break == 1
    # Bounded strictly by 1 bell per 2.05s (~48,780 bonus DPS), NOT by striker's 5.0/s speed!
    assert res.bonus_dps == pytest.approx(100_000.0 / 2.05, rel=1e-2)


def test_spatial_overlap_scales_with_blast_radius_and_respects_rule_cap():
    assert compute_spatial_overlap(n_spawned=6, blast_radius_m=2.0, spacing_m=0.9, wall_length_m=5.6, max_rule_overlap=1) == 1
    small = compute_spatial_overlap(n_spawned=8, blast_radius_m=0.8, spacing_m=1.0, wall_length_m=8.0, max_rule_overlap=8, boss_hitbox_radius_m=0.5)
    large = compute_spatial_overlap(n_spawned=8, blast_radius_m=3.0, spacing_m=1.0, wall_length_m=8.0, max_rule_overlap=8, boss_hitbox_radius_m=0.5)
    assert small < large <= 8


# ---------------------------------------------------------------------------
# 4. Live `game.sqlite` Extraction & `scripts/combo_hypotheses.py` CLI Tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_GAME_SQLITE, reason="game.sqlite not available")
def test_extract_mechanic_primitives_from_real_game_sqlite():
    cat = extract_mechanic_primitives()
    objs = cat.destructible_objects

    # Core destructible objects must be extracted directly from game.sqlite stats
    for required in ("Frost Wall", "Shield Wall", "Tempest Bell", "Molten Forge", "Hollow Focus", "Glacial Bolt", "Grim Pillars", "Orb of Storms", "Lightning Rod", "Earthshatter"):
        assert required in objs, f"Missing destructible object {required!r}"

    assert objs["Frost Wall"].object_hp == pytest.approx(12714.0)
    assert objs["Frost Wall"].wall_length_m == pytest.approx(5.6)
    assert objs["Frost Wall"].cooldown_s == pytest.approx(3.0)
    assert objs["Frost Wall"].blast_radius_m == pytest.approx(2.0)

    assert objs["Shield Wall"].object_hp == pytest.approx(12714.0)
    assert objs["Shield Wall"].wall_length_m == pytest.approx(7.0)
    assert objs["Shield Wall"].max_active == 2

    assert objs["Tempest Bell"].hit_limit == 10
    assert objs["Tempest Bell"].shockwave_cd_s == pytest.approx(0.3)
    assert objs["Tempest Bell"].max_active == 3
    assert objs["Tempest Bell"].required_combo == 4

    assert objs["Hollow Focus"].hit_limit == 1
    assert objs["Hollow Focus"].repeat_interval_s == pytest.approx(2.05)

    # Key payoffs & state edges
    payoff_names = {p.source_name for p in cat.payoffs}
    for name in ("Herald of Chayula", "Dreamer's Wrath", "Soulrend", "Soul Extraction", "Living Bomb", "Contagion", "Elemental Sundering", "Hexblast", "Snap", "Fragmentation Rounds"):
        assert name in payoff_names, f"Missing payoff primitive {name!r}"

    assert cat.game_constants.get("ImpaleMaximumStacks") == pytest.approx(20.0)
    assert len(cat.producers_for("decay")) >= 3
    assert len(cat.consumers_for("decay")) >= 2


@pytest.mark.skipif(not HAS_GAME_SQLITE, reason="game.sqlite not available")
def test_combo_hypotheses_cli_surfaces_tier2_chayula_and_excludes_disproved():
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "combo_hypotheses.py"), "--json", "--top", "1000"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    entries = payload["entries"]
    assert any(e["evidence"].get("scope") == "comet" for e in entries)
    for item in load_verified_interactions().hypotheses():
        if item.evidence.get("scope") == "comet":
            row = next(e for e in entries if e["rule_id"] == item.id)
            assert row["registered"] and row["tier"] == 2
            assert row["evidence"] == item.evidence
            assert row["verification_questions"]
    rule_ids = {e["rule_id"] for e in entries}

    # Tier 2 Frost Wall + Herald of Chayula MUST be surfaced with exact questions
    fw_chayula = [
        e for e in entries
        if e["rule_id"] == "frost_wall_friendly_hit_herald_of_chayula_decay" and e["producer"] == "Frost Wall"
    ]
    assert len(fw_chayula) == 1
    assert fw_chayula[0]["tier"] == 2
    assert fw_chayula[0]["status"] == "unverified_hypothesis"
    assert len(fw_chayula[0]["verification_questions"]) == 2
    assert fw_chayula[0]["conservative_lift"] is not None

    # Disproved rules MUST never appear
    assert "shield_wall_multi_segment_shotgun" not in rule_ids
    assert "frost_wall_overkill_trampletoe_herald_of_ash" not in rule_ids
