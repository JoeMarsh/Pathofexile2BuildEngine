"""M1 controls for `orb_of_storms_cast_trigger`.

The documented extra bolt needs a Spell cast near the Orb. The four-second
interval is separate. Both share the six-bolt limit. Official scoring has no
position or timing observation, so it credits interval bolts only.
"""

from __future__ import annotations

import inspect
import re
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from poe2_engine.credit_decisions import EventEvidence, reconcile
from poe2_engine.mechanic_primitives import (
    DestructibleObjectSpec,
    classify_interaction_tier,
    default_game_sqlite_path,
    extract_mechanic_primitives,
    load_verified_interactions,
)
from poe2_engine.pob_runtime import GroupWitness
from poe2_engine.proxy_rotation import ProxyActor, price_proxy_rotation
from test_skill_geometry_sim import _base_stats, _load_gd

RULE = "orb_of_storms_cast_trigger"
HAS_GAME_SQLITE = default_game_sqlite_path() is not None
SRC = Path(__file__).resolve().parents[1] / "src" / "poe2_engine"


def _orb(**over) -> DestructibleObjectSpec:
    base = DestructibleObjectSpec(
        skill_name="Orb of Storms", granted_effect_id="OrbOfStormsPlayer", object_kind="orb", max_active=1,
        per_cast_count=None, wall_length_m=None, object_hp=None, hit_limit=6, shockwave_cd_s=0.0,
        ailment_threshold=None, blast_radius_m=5.6, secondary_radius_m=3.6, duration_s=12.0, cast_time_s=0.8,
        cooldown_s=0.0, mana_cost=129.0, expand_delay_s=0.0, tags=("spell", "lightning", "aoe", "duration"),
        skill_types=("Orb",), bolt_interval_s=4.0,
        stat_ids=("orb_of_storms_base_bolt_frequency_ms", "orb_of_storms_maximum_number_of_hits",
                  "orb_of_storms_base_maximum_number_of_orbs", "base_skill_effect_duration"),
    )
    return replace(base, **over)


SPAWNER = ProxyActor(name="Orb of Storms", average_hit=95_000.0, speed=1.25, mana_cost=129.0)
TAGS = {
    "Arc": ("spell", "lightning", "chaining"),
    "Fireball": ("spell", "fire", "projectile"),
    "Lightning Arrow": ("attack", "lightning", "projectile"),
    "Ice Strike": ("attack", "cold", "melee", "strike"),
}


def _actor(name: str, **over) -> ProxyActor:
    return replace(ProxyActor(name=name, average_hit=15_625.0, own_dps=50_000.0, speed=3.2, mana_cost=18.0,
                              tags=TAGS[name]), **over)


def _near(**over) -> EventEvidence:
    return replace(EventEvidence(source="test:nearby paid casts", producer_active=True, proximity="established",
                                 paid_actions_in_window=40.0), **over)


def _by_component(res):
    return {d.component: d for d in res.decisions}


@pytest.mark.skipif(not HAS_GAME_SQLITE, reason="game.sqlite not available")
def test_client_values_match_registry():
    orb = extract_mechanic_primitives().destructible_objects["Orb of Storms"]
    assert (orb.granted_effect_id, orb.max_active, orb.hit_limit) == ("OrbOfStormsPlayer", 1, 6)
    assert (orb.bolt_interval_s, orb.duration_s) == (4.0, 12.0)
    rule = load_verified_interactions().get(RULE)
    assert rule.is_verified and rule.evidence["patch"] == load_verified_interactions().game_patch
    assert rule.part_supported("bolt_values") and rule.part_supported("interval_bolts")
    assert rule.part_supported("cast_trigger_eligibility")
    assert not rule.part_supported("cast_trigger_frequency") and not rule.part_supported("realised_benefit")


def test_attack_never_matches_cast_trigger():
    reg = load_verified_interactions()
    for name in ("Arc", "Fireball"):
        tier, rule = classify_interaction_tier("Orb of Storms", name, reg, consumer_tags=set(TAGS[name]))
        assert (tier, rule.id) == (1, RULE)
    for name in ("Lightning Arrow", "Ice Strike"):
        tier, rule = classify_interaction_tier("Orb of Storms", name, reg, consumer_tags=set(TAGS[name]))
        assert (tier, rule) == (3, None)
        # Naming the rule or handing over nearby-cast evidence cannot bring the attack back.
        for kwargs in ({}, {"rule_id": RULE}, {"interaction": reg.get(RULE)}):
            res = price_proxy_rotation(_orb(), SPAWNER, _actor(name), registry=reg, event_evidence=_near(), **kwargs)
            assert not res.active and res.bonus_dps == 0.0
            assert res.realized_dps == res.solo_baseline_dps
    blocked = price_proxy_rotation(_orb(), SPAWNER, _actor("Lightning Arrow"), registry=reg, rule_id=RULE)
    assert blocked.blocked_reason == "ineligible:consumer_missing_required_tag:spell"
    assert [(d.component, d.allowed) for d in blocked.decisions] == [("eligibility", False)]


@pytest.mark.parametrize("duration, limit, bolts", [
    (3.99, 6, 0), (4.0, 6, 0), (4.01, 6, 1), (11.99, 6, 2), (12.0, 6, 2), (12.0, 1, 1), (40.0, 6, 6), (12.0, None, 0),
])
def test_interval_only_bolts_respect_duration_and_limit(duration, limit, bolts):
    reg = load_verified_interactions()
    res = price_proxy_rotation(_orb(duration_s=duration, hit_limit=limit), SPAWNER, _actor("Arc"), registry=reg)
    rows = _by_component(res)
    assert rows["interval_bolts"].amount == bolts
    assert rows["interval_bolts"].allowed is (bolts > 0)
    assert not rows["cast_trigger_bolts"].allowed and rows["cast_trigger_bolts"].amount == 0
    # Exactly the consumer's own casts plus the interval bolts, once.
    window = duration
    cycle = max(0.25, 1 / SPAWNER.speed + window)
    expected = (window * 3.2 * 15_625.0 + bolts * 95_000.0) / cycle
    assert res.realized_dps == pytest.approx(expected, rel=1e-6)


def test_official_paths_withhold_cast_trigger_without_observed_proximity():
    reg = load_verified_interactions()
    for name in ("Arc", "Fireball"):
        res = price_proxy_rotation(_orb(), SPAWNER, _actor(name), registry=reg)
        cast = _by_component(res)["cast_trigger_bolts"]
        assert (cast.allowed, cast.amount, cast.reason) == (False, 0.0, "proximity_unobserved")
        assert dict(cast.prerequisites)["proximity"] == "unknown"
        assert cast.denied_amount == 6  # The request is recorded, not paid.
    # Official entry points cannot be handed the observation.
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, evaluate_tier1_proxy_rotation

    for fn in (evaluate_tier1_proxy_rotation, evaluate_paid_boss_cycle):
        assert "event_evidence" not in inspect.signature(fn).parameters
    for path in SRC.glob("*.py"):
        if path.name != "proxy_rotation.py":
            assert not re.search(r"event_evidence\s*=", path.read_text(encoding="utf-8")), path.name


@pytest.mark.parametrize("name", ["Arc", "Fireball"])
def test_observed_paid_nearby_spell_earns_bounded_cast_bolts(name):
    reg = load_verified_interactions()
    silent = price_proxy_rotation(_orb(), SPAWNER, _actor(name), registry=reg)
    res = price_proxy_rotation(_orb(), SPAWNER, _actor(name), registry=reg, event_evidence=_near())
    rows = _by_component(res)
    cast, interval = rows["cast_trigger_bolts"], rows["interval_bolts"]
    assert cast.allowed and cast.amount > 0 and cast.source == "test:nearby paid casts"
    assert all(state == "established" for _, state in cast.prerequisites)
    assert cast.amount + interval.amount == 6  # Shared limit, no overflow.
    assert res.bonus_dps > silent.bonus_dps
    # Two observed paid casts cannot fire more than two extra bolts.
    two = price_proxy_rotation(_orb(), SPAWNER, _actor(name), registry=reg,
                               event_evidence=_near(paid_actions_in_window=2.0))
    assert _by_component(two)["cast_trigger_bolts"].amount == 2


@pytest.mark.parametrize("evidence, obj, reason", [
    (_near(producer_active=False), _orb(), "producer_not_active"),
    (_near(proximity="distant"), _orb(), "cast_not_nearby"),
    (_near(proximity="unknown"), _orb(), "proximity_unobserved"),
    (_near(paid_actions_in_window=0.0), _orb(), "no_paid_cast"),
    (_near(paid_actions_in_window=None), _orb(), "no_paid_cast"),
    (_near(), _orb(hit_limit=3, duration_s=60.0), None),
])
def test_missing_prerequisites_earn_no_cast_bolt(evidence, obj, reason):
    reg = load_verified_interactions()
    res = price_proxy_rotation(obj, SPAWNER, _actor("Arc"), registry=reg, event_evidence=evidence)
    rows = _by_component(res)
    if reason is None:
        # The limit caps the total. Interval and cast bolts never exceed it together.
        assert rows["interval_bolts"].amount + rows["cast_trigger_bolts"].amount == 3
        return
    cast = rows["cast_trigger_bolts"]
    assert (cast.allowed, cast.amount, cast.reason) == (False, 0.0, reason)
    silent = price_proxy_rotation(obj, SPAWNER, _actor("Arc"), registry=reg)
    assert res.realized_dps == silent.realized_dps


def test_interval_bolts_spend_the_limit_before_cast_bolts():
    reg = load_verified_interactions()
    # A slow caster leaves the full window. Two interval bolts exhaust a limit of two.
    slow = _actor("Arc", speed=0.01, own_dps=156.25)
    res = price_proxy_rotation(_orb(hit_limit=2), SPAWNER, slow, registry=reg,
                               event_evidence=_near(paid_actions_in_window=1.0))
    rows = _by_component(res)
    assert rows["interval_bolts"].amount == 2
    assert rows["cast_trigger_bolts"].reason == "hit_limit_exhausted"


def test_unsupported_part_cannot_be_recovered_by_evidence(tmp_path):
    import json

    raw = json.loads((SRC / "verified_interactions.json").read_text(encoding="utf-8"))
    rule = next(r for r in raw["interactions"] if r["id"] == RULE)
    rule["parts"]["cast_trigger_eligibility"]["state"] = "unresolved"
    rule["parts"]["interval_bolts"]["state"] = "excluded"
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    res = price_proxy_rotation(_orb(), SPAWNER, _actor("Arc"), registry=load_verified_interactions(path),
                               event_evidence=_near())
    assert {d.component: d.reason for d in res.decisions if not d.allowed} == {
        "interval_bolts": "part_not_supported", "cast_trigger_bolts": "part_not_supported"}
    assert res.bonus_dps == 0.0


def _groups(name: str, with_orb: bool = True):
    main = GroupWitness(index=1, label="Main Skill", gem_name=name, own_dps=50_000.0, average_damage=15_625.0,
                        speed=3.2, mana_cost=18.0)
    orb = GroupWitness(index=2, label="Co-DPS (Orb of Storms)", gem_name="Orb of Storms", own_dps=200_000.0,
                       average_damage=95_000.0, speed=2.0, mana_cost=30.0)
    return [main, orb] if with_orb else [main]


@pytest.mark.skipif(not HAS_GAME_SQLITE, reason="game.sqlite not available")
def test_paid_cycle_controls():
    """The strong synthetic orb from the review reached 218,458.94 paid DPS for every companion."""
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, evaluate_tier1_proxy_rotation

    gd = _load_gd()
    st = _base_stats(effective_dps=50_000, speed=3.2, average_damage=15_625, mana_cost=18, mana_regen=220)
    paid = {}
    for name in TAGS:
        gem = gd.find_gem(name)
        for with_orb in (True, False):
            groups = _groups(name, with_orb)
            proxy = evaluate_tier1_proxy_rotation(gem, st, groups, gd)
            m = evaluate_paid_boss_cycle(gem, [], st, groups, gd, one_button=False)
            paid[name, with_orb] = m
            if name in ("Lightning Arrow", "Ice Strike") or not with_orb:
                assert proxy is None
                assert (m.proxy_tier, m.proxy_bonus_dps, m.proxy_rule_id) == (0, 0.0, "")
                assert not any(d.allowed and d.rule_id == RULE and d.component != "eligibility"
                               for d in m.proxy_decisions)
        # An attack gains nothing from the orb. It still pays the orb's upkeep time.
        if name in ("Lightning Arrow", "Ice Strike"):
            assert paid[name, True].realized_paid_dps <= paid[name, False].realized_paid_dps
            denied = [d for d in paid[name, True].proxy_decisions if d.rule_id == RULE]
            assert [(d.component, d.allowed) for d in denied] == [("eligibility", False)]
            assert "spell" in denied[0].reason

    for name in ("Arc", "Fireball"):
        m = paid[name, True]
        rows = {d.component: d for d in m.proxy_decisions if d.rule_id == RULE}
        assert rows["cast_trigger_bolts"].reason == "proximity_unobserved"
        assert rows["interval_bolts"].amount == 2
        assert m.proxy_rule_id == RULE and 0 < m.proxy_bonus_dps < 25_000
        # Two bolts of 95,000 in a 12.5 s cycle. The old model paid six in 2.4 s.
        assert m.realized_paid_dps < 100_000 < 218_458
        # Never more than the caster's own damage plus two paid interval bolts per cycle.
        assert m.realized_paid_dps <= 50_000 + 2 * 95_000 / 12.5 + 1
        credited = [replace(d, unit="dps", amount=d.amount * 95_000 / 12.5)
                    for d in m.proxy_decisions if d.component == "interval_bolts"]
        assert reconcile(credited, m.realized_paid_dps - 50_000).ok


def test_partner_and_package_selection_reject_attack_pair():
    from poe2_engine.package_search import _partner_options
    from poe2_engine.partner_screen import _eligible
    from poe2_engine.synergy import ComboPair

    gd = _load_gd()
    reg = load_verified_interactions()
    orb = gd.find_gem("Orb of Storms")
    for name, expected in (("Arc", RULE), ("Fireball", RULE), ("Lightning Arrow", None), ("Ice Strike", None)):
        rule = _eligible(gd.find_gem(name), orb, reg)
        assert (rule.id if rule else None) == expected

    class Graph:
        def candidate_combo_partners(self, gem, weapon_type=None, limit=6):
            return [ComboPair(gem.name, name, "proxy", "co_dps_payoff", True, 1.0)
                    for name in ("Arc", "Lightning Arrow")]

    options = {partner.name: rules for _, partner, rules in
               _partner_options(gd, orb, "Staff", Graph(), reg, False, None) if partner}
    # The attack stays an ordinary proposal with no rule credit attached.
    assert options == {"Arc": (RULE,), "Lightning Arrow": ()}


def test_preview_fixture_grants_no_attack_bonus():
    """Real headless Preview at level 20, quality 0, no supports. Calculator specimens, not builds."""
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, evaluate_tier1_proxy_rotation

    if not HAS_GAME_SQLITE:
        pytest.skip("game.sqlite not available")
    gd = _load_gd()
    try:
        worker = PoBWorker()
    except Exception as exc:  # Preview not installed
        pytest.skip(f"Preview unavailable: {exc}")
    with closing(worker) as w:
        for name in TAGS:
            base = {"Lightning Arrow": "Crude Bow", "Ice Strike": "Wrapped Quarterstaff"}.get(name)
            items = [] if not base else [dict(slot="Weapon 1", raw="Rarity: NORMAL\n" + base + "\nImplicits: 0")]
            spec = dict(classId=2, ascendancyId=0, level=95, nodes=[], mainSocketGroup=1, items=items, skills=[
                dict(label="Main Skill" if skill == name else "Co-DPS (Orb of Storms)",
                     gems=[dict(name=skill, level=20, quality=0)], includeInFullDPS=True)
                for skill in (name, "Orb of Storms")])
            ev = w.evaluate_spec(spec)
            assert ev.ok, ev.error
            groups = w.witness_groups()
            assert {g.gem_name for g in groups} == {name, "Orb of Storms"}
            trace: list = []
            proxy = evaluate_tier1_proxy_rotation(gd.find_gem(name), ev.stats, groups, gd, trace=trace)
            m = evaluate_paid_boss_cycle(gd.find_gem(name), [], ev.stats, groups, gd, one_button=False)
            if name in ("Lightning Arrow", "Ice Strike"):
                # The review measured a +20.85 proxy bonus for Lightning Arrow here.
                assert proxy is None and m.proxy_bonus_dps == 0.0 and m.proxy_rule_id == ""
            assert not any(d.component == "cast_trigger_bolts" and d.allowed for d in trace)
