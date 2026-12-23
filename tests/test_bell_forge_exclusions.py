"""M2 controls for `tempest_bell_strike_shockwave` and `molten_forge_anvil_strike`.

Client stat sets TempestBellPlayer 427 and MoltenForgeFallPlayer 430 both carry
`cannot_damage_bell_or_anvil`. Neither action may earn the other's shockwaves,
however profitable. Eligible strikes keep the 300 ms cooldown, the per-object
hit limit and a combo payment for every placement.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from poe2_engine.mechanic_primitives import (
    DestructibleObjectSpec,
    classify_interaction_tier,
    default_game_sqlite_path,
    extract_mechanic_primitives,
    load_verified_interactions,
)
from poe2_engine.pob_runtime import GroupWitness
from poe2_engine.proxy_rotation import ProxyActor, price_proxy_rotation
from test_mechanic_primitives import _make_tempest_bell_obj
from test_skill_geometry_sim import _base_stats, _load_gd

BELL, ANVIL = "tempest_bell_strike_shockwave", "molten_forge_anvil_strike"
FLAG = "cannot_damage_bell_or_anvil"
HAS_GAME_SQLITE = default_game_sqlite_path() is not None


def _anvil(**over) -> DestructibleObjectSpec:
    return replace(DestructibleObjectSpec(
        skill_name="Molten Forge", granted_effect_id="MoltenForgeAnvilPlayer", object_kind="bell_anvil",
        max_active=1, per_cast_count=None, wall_length_m=None, object_hp=None, hit_limit=6, shockwave_cd_s=0.3,
        ailment_threshold=6357.0, blast_radius_m=2.4, secondary_radius_m=0.0, duration_s=10.0, cast_time_s=1.0,
        cooldown_s=6.0, mana_cost=98.0, expand_delay_s=0.0, tags=("attack", "melee", "slam", "fire"),
        stat_ids=("anvil_hit_limit", "anvil_shockwave_cooldown_ms", "base_number_of_anvils_allowed", FLAG),
    ), **over)


def _bell(**over) -> DestructibleObjectSpec:
    return replace(_make_tempest_bell_obj(), **over)


BELL_ACTOR = ProxyActor(name="Tempest Bell", average_hit=60_000.0, speed=1.5, cooldown_s=0.5, mana_cost=98.0,
                        tags=("attack", "melee"), stat_ids=("is_bell_skill", "bell_hit_limit", FLAG))
FORGE_ACTOR = ProxyActor(name="Molten Forge", average_hit=60_000.0, speed=1.0, cooldown_s=6.0, mana_cost=98.0,
                         tags=("attack", "melee", "slam"), stat_ids=("skill_unscalable_fall_time_ms", FLAG))
STRIKER = ProxyActor(name="Ice Strike", average_hit=15_000.0, own_dps=48_000.0, speed=3.2, mana_cost=12.0,
                     tags=("attack", "strike", "melee"), stat_ids=("melee_strike_bonus",))


@pytest.mark.skipif(not HAS_GAME_SQLITE, reason="game.sqlite not available")
def test_client_action_sets_carry_the_exclusion():
    cat = extract_mechanic_primitives()
    for name in ("Tempest Bell", "Molten Forge"):
        assert FLAG in cat.skill_stats_index[name]
    assert FLAG not in cat.skill_stats_index["Ice Strike"]
    bell, anvil = cat.destructible_objects["Tempest Bell"], cat.destructible_objects["Molten Forge"]
    assert (bell.shockwave_cd_s, bell.hit_limit, bell.required_combo, bell.max_active) == (0.3, 10, 4, 3)
    assert (anvil.shockwave_cd_s, anvil.hit_limit) == (0.3, 6)


@pytest.mark.parametrize("obj, spawner, consumer, rule_id", [
    (_bell(), BELL_ACTOR, FORGE_ACTOR, BELL),
    (_anvil(), FORGE_ACTOR, BELL_ACTOR, ANVIL),
])
@pytest.mark.parametrize("scale", [1.0, 1_000.0])
def test_forbidden_directions_earn_zero_however_profitable(obj, spawner, consumer, rule_id, scale):
    reg = load_verified_interactions()
    rich = replace(spawner, average_hit=spawner.average_hit * scale)
    tier, rule = classify_interaction_tier(obj.skill_name, consumer.name, reg, producer_tags=set(obj.tags),
                                           consumer_tags=set(consumer.tags), consumer_stats=set(consumer.stat_ids))
    assert rule is None and tier == 3
    for kwargs in ({}, {"rule_id": rule_id}, {"interaction": reg.get(rule_id)}):
        # The anvil's rule is unverified. Exploration opens it, and the exclusion still holds.
        res = price_proxy_rotation(obj, rich, consumer, registry=reg, allow_tier2=True, **kwargs)
        assert not res.active and res.bonus_dps == 0.0
        denied = [d for d in res.decisions if d.rule_id == rule_id]
        assert denied and not any(d.allowed for d in denied)
        # Only a Strike rings the anvil and the Bell is none, so that way is closed twice.
        assert denied[0].reason in ([f"consumer_excluded_stat:{FLAG}"] + ["consumer_endpoint_mismatch"] * (rule_id == ANVIL))


@pytest.mark.parametrize("obj, spawner, rule_id", [(_bell(), BELL_ACTOR, BELL), (_anvil(), FORGE_ACTOR, ANVIL)])
def test_eligible_strike_still_earns_shockwaves(obj, spawner, rule_id):
    reg = load_verified_interactions()
    res = price_proxy_rotation(obj, spawner, STRIKER, registry=reg, allow_tier2=True)
    assert res.active and res.rule_id == rule_id and res.bonus_dps > 0
    assert res.tier == (1 if rule_id == BELL else 2)
    wave = next(d for d in res.decisions if d.component == "shockwaves")
    assert wave.allowed and wave.amount <= obj.hit_limit * max(1, res.k_overlap)


@pytest.mark.parametrize("obj, spawner, rule_id", [(_bell(), BELL_ACTOR, BELL), (_anvil(), FORGE_ACTOR, ANVIL)])
def test_a_herald_or_warcry_strikes_nothing(obj, spawner, rule_id):
    """Three builds with Molten Forge were paid for the strikes of Herald of Thunder, one a second."""
    reg = load_verified_interactions()
    for tags, speed in ((("attack", "herald", "strike"), 0.0), (("attack", "strike"), 0.0),
                        (("attack", "herald", "strike"), 1.0), (("attack", "warcry", "strike"), 1.0)):
        res = price_proxy_rotation(obj, spawner, replace(STRIKER, name="Herald", tags=tags, speed=speed), registry=reg,
                                   allow_tier2=True, rule_id=rule_id)
        assert not res.active and res.bonus_dps == 0.0 and res.blocked_reason == "ineligible:consumer_never_strikes"


@pytest.mark.parametrize("speed, per_second", [(2.0, 2.0), (3.0, 3.0), (5.0, 2.5), (6.0, 3.0), (7.0, 7 / 3)])
def test_a_shockwave_waits_for_the_first_hit_after_the_cooldown(speed, per_second):
    striker = replace(STRIKER, speed=speed, own_dps=15_000.0 * speed)
    res = price_proxy_rotation(_bell(per_cast_count=1, required_combo=0, hit_limit=1000), BELL_ACTOR, striker,
                               registry=load_verified_interactions())
    wave = next(d for d in res.decisions if d.component == "shockwaves")
    assert wave.amount == pytest.approx(per_second * 6.0)


def test_unknown_consumer_stats_deny_instead_of_assuming_clean(monkeypatch):
    import poe2_engine.mechanic_primitives as mp

    monkeypatch.setitem(mp._SKILL_STATS_CACHE, "index", None)
    mystery = ProxyActor(name="Unindexed Strike", average_hit=15_000.0, own_dps=48_000.0, speed=3.2,
                         tags=("attack", "strike"))
    res = price_proxy_rotation(_bell(), BELL_ACTOR, mystery, registry=load_verified_interactions())
    assert not res.active and res.bonus_dps == 0.0
    assert res.decisions[0].reason == "consumer_exclusion_stats_unavailable"


def test_each_placement_pays_its_own_combo():
    reg = load_verified_interactions()
    one = price_proxy_rotation(_bell(per_cast_count=1), BELL_ACTOR, STRIKER, registry=reg)
    # `multi_bell_overlap` is unresolved, so the official registry prices one bell however many are placed.
    capped = price_proxy_rotation(_bell(per_cast_count=3), BELL_ACTOR, STRIKER, registry=reg)
    paid = lambda r: dict(next(d for d in r.decisions if d.component == "shockwaves").resources_paid)
    assert capped.k_overlap == 1 and paid(capped)["combo_hits"] == 4 and capped.bonus_dps == one.bonus_dps
    held = next(d for d in capped.decisions if d.component == "multi_bell_overlap")
    assert not held.allowed and held.denied_amount == 2 and held.reason == "part_not_supported:multi_bell_overlap"
    # With that part supported (fixture only), each placement still pays its own combo.
    bell = reg.get(BELL)
    parts = tuple(replace(p, state="supported") if p.id == "multi_bell_overlap" else p for p in bell.parts)
    three = price_proxy_rotation(_bell(per_cast_count=3), BELL_ACTOR, STRIKER, registry=reg,
                                 interaction=replace(bell, parts=parts))
    assert (one.k_overlap, three.k_overlap) == (1, 3)
    assert (paid(one)["combo_hits"], paid(three)["combo_hits"]) == (4, 12)
    # Twelve combo hits at 3.2 attacks a second outlast one bell's ten-hit window.
    assert three.cycle_seconds >= 3 / BELL_ACTOR.speed + 12 / 3.2 - 1e-6
    # A striker too slow to build the combo inside the sustained horizon places nothing.
    slow = replace(STRIKER, speed=0.05, own_dps=750.0)
    none = price_proxy_rotation(_bell(per_cast_count=1), BELL_ACTOR, slow, registry=reg)
    assert not none.active and none.blocked_reason == "insufficient_combo" and none.bonus_dps == 0.0


@pytest.mark.parametrize("speed, per_second", [(2.0, 2.0), (1 / 0.3, 1 / 0.3), (10.0, 1 / 0.3), (50.0, 1 / 0.3)])
def test_shockwave_cooldown_boundary_and_hit_cap(speed, per_second):
    reg = load_verified_interactions()
    striker = replace(STRIKER, speed=speed, own_dps=15_000.0 * speed)
    res = price_proxy_rotation(_bell(per_cast_count=1, required_combo=0), BELL_ACTOR, striker, registry=reg)
    wave = next(d for d in res.decisions if d.component == "shockwaves")
    assert wave.amount == pytest.approx(min(10.0, per_second * 6.0))
    assert wave.amount / wave.window_s <= 1 / 0.3 + 1e-6
    # The placement cooldown bounds replacement.
    assert res.cycle_seconds >= 0.5


def test_missing_placement_earns_nothing():
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    gd = _load_gd()
    st = _base_stats(effective_dps=260_000, speed=3.2, average_damage=81_250, mana_cost=18, mana_regen=220)
    main = GroupWitness(index=1, label="Main Skill", gem_name="Ice Strike", own_dps=260_000.0,
                        average_damage=81_250.0, speed=3.2, mana_cost=18.0)
    m = evaluate_paid_boss_cycle(gd.find_gem("Ice Strike"), [], st, [main], gd, one_button=False)
    assert (m.proxy_tier, m.proxy_bonus_dps, m.proxy_decisions) == (0, 0.0, ())


@pytest.mark.skipif(not HAS_GAME_SQLITE, reason="game.sqlite not available")
@pytest.mark.parametrize("main_name, partner_name", [("Molten Forge", "Tempest Bell"), ("Tempest Bell", "Molten Forge")])
@pytest.mark.parametrize("main_dps, partner_hit", [(260_000.0, 95_000.0), (2_000.0, 9_500_000.0), (9_000_000.0, 50.0)])
def test_paid_cycle_rejects_both_directions_at_any_damage(main_name, partner_name, main_dps, partner_hit):
    """The review saw a reverse anvil benefit after lowering main damage and raising the bell hit."""
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    gd = _load_gd()
    st = _base_stats(effective_dps=main_dps, speed=1.6, average_damage=main_dps / 1.6, mana_cost=18, mana_regen=220)
    groups = [
        GroupWitness(index=1, label="Main Skill", gem_name=main_name, own_dps=main_dps,
                     average_damage=main_dps / 1.6, speed=1.6, mana_cost=18.0),
        GroupWitness(index=2, label=f"Co-DPS ({partner_name})", gem_name=partner_name, own_dps=partner_hit * 2,
                     average_damage=partner_hit, speed=2.0, mana_cost=30.0),
    ]
    m = evaluate_paid_boss_cycle(gd.find_gem(main_name), [], st, groups, gd, one_button=False)
    assert (m.proxy_tier, m.proxy_bonus_dps, m.proxy_rule_id) == (0, 0.0, "")
    rules = {d.rule_id: d for d in m.proxy_decisions}
    assert set(rules) == {BELL, ANVIL} and not any(d.allowed for d in rules.values())
    assert rules[BELL].reason == f"consumer_excluded_stat:{FLAG}"


@pytest.mark.skipif(not HAS_GAME_SQLITE, reason="game.sqlite not available")
@pytest.mark.parametrize("producer, rule_id", [("Tempest Bell", BELL), ("Molten Forge", "")])
def test_paid_cycle_keeps_eligible_strike(producer, rule_id):
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    gd = _load_gd()
    st = _base_stats(effective_dps=260_000, speed=3.2, average_damage=81_250, mana_cost=18, mana_regen=220)
    groups = [
        GroupWitness(index=1, label="Main Skill", gem_name="Ice Strike", own_dps=260_000.0,
                     average_damage=81_250.0, speed=3.2, mana_cost=18.0),
        GroupWitness(index=2, label=f"Co-DPS ({producer})", gem_name=producer, own_dps=2_000_000.0,
                     average_damage=950_000.0, speed=2.0, mana_cost=30.0),
    ]
    m = evaluate_paid_boss_cycle(gd.find_gem("Ice Strike"), [], st, groups, gd, one_button=False)
    if not rule_id:
        assert (m.proxy_tier, m.proxy_rule_id, m.proxy_bonus_dps) == (0, "", 0.0), "the anvil's rule is unverified"
        return
    assert (m.proxy_tier, m.proxy_rule_id) == (1, rule_id) and m.proxy_bonus_dps > 0
    wave = next(d for d in m.proxy_decisions if d.rule_id == rule_id and d.component == "shockwaves")
    assert wave.allowed and all(state == "established" for _, state in wave.prerequisites)


@pytest.mark.skipif(not HAS_GAME_SQLITE, reason="game.sqlite not available")
def test_shockwaves_come_on_top_of_the_priced_strike():
    """The Bell saves with a part that deals no damage. Its third part is the shockwave, and the strikes keep their price."""
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    gd = _load_gd()
    shockwave = gd.find_gem("Tempest Bell").stat_sets[2]
    assert shockwave["label"] == "Shockwave"
    # Half of this build's damage is not the plain strike, so replacing the strike would lose against it.
    st = _base_stats(effective_dps=260_000, speed=3.2, average_damage=40_000, mana_cost=18, mana_regen=220)

    def paid(hit, regen=220):
        groups = [
            GroupWitness(index=1, label="Main Skill", gem_name="Ice Strike", own_dps=128_000.0,
                         average_damage=40_000.0, speed=3.2, mana_cost=18.0),
            GroupWitness(index=2, label="Combo (Tempest Bell)", gem_name="Tempest Bell", own_dps=hit * 2,
                         average_damage=hit, speed=2.0, mana_cost=140.0),
        ]
        return evaluate_paid_boss_cycle(gd.find_gem("Ice Strike"), [], replace(st, mana_regen=regen), groups, gd)

    none, some = paid(0.0), paid(20_000.0)
    assert none.proxy_bonus_dps == 0 < some.proxy_bonus_dps
    # Ten shockwaves of 20,000 fit into a placement cycle of about 3.6 seconds.
    assert some.realized_paid_dps - none.realized_paid_dps == pytest.approx(some.proxy_bonus_dps, rel=.01)
    assert 20_000 < some.proxy_bonus_dps < 10 * 20_000 / 3


def test_selection_paths_do_not_pair_bell_with_forge():
    from poe2_engine.partner_screen import _eligible

    if not HAS_GAME_SQLITE:
        pytest.skip("game.sqlite not available")
    gd = _load_gd()
    reg = load_verified_interactions()
    bell, forge, strike = (gd.find_gem(n) for n in ("Tempest Bell", "Molten Forge", "Ice Strike"))
    assert _eligible(bell, forge, reg) is None and _eligible(forge, bell, reg) is None
    # The anvil's rule is unverified, so its pair is not offered either.
    assert _eligible(strike, bell, reg).id == BELL and _eligible(strike, forge, reg) is None
