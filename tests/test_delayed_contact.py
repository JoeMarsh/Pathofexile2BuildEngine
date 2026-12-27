"""Verify delayed contacts and their native damage independently of build choices."""
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.rage import RageAction, RageHit, RageRules, simulate_rage
from poe2_engine.rage_pricing import RageCurve
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_native_impact_and_eruption_are_part_independent_and_wrapper_dps_is_preserved():
    spec = dict(classId=2, ascendancyId=0, level=90, nodes=[],
                items=[{"slot": "Weapon 1", "raw": "Rarity: Normal\nWooden Club"}],
                config={"customMods": "Gain 4 Rage on Melee Hit"},
                includeGroupWitness=True, activeWeaponSet=1, mainSocketGroup=1)

    def probe(name, part, quality=0):
        skill = dict(gems=[dict(name=name, level=20, quality=quality, statSet=part)])
        ev = worker.evaluate_spec(dict(spec, skills=[skill]))
        assert ev.ok, ev.error
        return ev.group_witnesses[0]

    with closing(PoBWorker()) as worker:
        impact = probe("Earthquake", 1)
        eruption = probe("Earthquake", 2)
        assert impact.impact_dps == eruption.impact_dps == impact.own_dps > 0
        assert impact.detonation_damage == eruption.detonation_damage == eruption.average_damage > 0
        assert impact.detonation_time == eruption.detonation_time == 4
        assert impact.detonation_limit == 4
        assert probe("Earthquake", 1, 20).detonation_limit == 6
        assert impact.rage_on_hit == eruption.rage_on_hit == 4
        assert impact.hit_chance == eruption.hit_chance > 0
        wrapper = probe("Rolling Slam", 1)
        first = probe("Rolling Slam", 2)
        assert wrapper.speed == first.speed
        assert wrapper.own_dps == wrapper.detonation_damage == 0
        assert wrapper.impact_dps == pytest.approx(first.average_damage * first.speed)
        assert wrapper.impact_dps > 0
        assert probe("Sunder", 1).impact_dps == 0


def test_gaps_expire_slots_and_drop_only_the_eruption_during_downtime():
    # One-second attacks, 4s delay, one slot. After the first three attacks,
    # downtime runs from 3 to 9, so the first patch expires in the gap.
    action = RageAction(1, hits=(RageHit(5, 1, patch_limit=1),))
    out = simulate_rage(RageRules(), [action], seconds=10, active_window=3, gap=6)
    assert out.end == 0
    assert not out.actions[0].detonation_probabilities
    # Two periods of contact. The first 5s window contains one eruption and
    # a second patch, which expires during the 6s gap. Another lands at 16.
    out = simulate_rage(RageRules(), [action], seconds=16, active_window=5, gap=6)
    assert out.hit_rate == pytest.approx(2/16)
    assert sum(p for _, p in out.actions[0].detonation_probabilities) == pytest.approx(2/10)


def test_patch_cost_uses_the_balance_at_launch_even_during_warmup():
    action = RageAction(1, cost=10, hits=(RageHit(3, 0, patch_limit=3),))
    out = simulate_rage(RageRules(), [action], initial=10, warmup=2, seconds=1)
    assert out.actions[0].distribution == {0: 1}
    assert out.actions[0].detonation_probabilities == ((10, 1),)
    assert out.spend_per_second == 0


def test_shatter_costs_both_actions_and_never_multiplies_delayed_damage_by_wall_overlap(gd, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.research_search import experiment
    monkeypatch.setattr(official_credit, "cautious_rate", lambda rule: 1.0)  # the counted share has its own test
    gem = gd.find_gem("Shield Wall")
    stats = replace(BuildStats.from_dict(dict(speed=1, hitChance=100, effectiveDPS=100)),
                    mana_cost=80, mana_regen=50, rage_on_hit=1)
    wall = GroupWitness(1, "", gem.name, speed=1, own_dps=100, hit_chance=100, mana_cost=80)
    slam = GroupWitness(2, "Co-DPS (attack)", "Earthquake", speed=1, own_dps=20, hit_chance=100,
                        mana_cost=120, detonation_damage=40, detonation_limit=2, detonation_time=4)
    groups = [wall, slam]
    # Official mode: unverified `own_second_part` earns 0 delayed Aftershock damage!
    paid_off = evaluate_paid_boss_cycle(gem, [], stats, groups, gd)
    assert paid_off.shatter_delayed_dps == 0.0
    assert paid_off.realized_paid_dps == pytest.approx((100 * paid_off.shatter_overlap + 20) / 4, abs=0.01)
    # Experimental mode (`own_second_part`): pays delayed Aftershock without multiplying it by wall overlap!
    with experiment({"own_second_part"}):
        paid = evaluate_paid_boss_cycle(gem, [], stats, groups, gd)
        assert paid.mana_throttle_mult == 0.5
        assert paid.utility_overhead_frac == 0
        expected_direct = (100 * paid.shatter_overlap + 20) / 4
        assert paid.shatter_delayed_dps == pytest.approx(40/4)
        assert paid.realized_paid_dps == pytest.approx(expected_direct + 10, abs=0.01)
        ev = SimpleNamespace(stats=stats, ok=True, group_witnesses=groups, active_weapon_set=1,
                             main_skill_name=gem.name)
        curve = RageCurve(gd, gem, (), ev, lambda n: replace_event(ev, n))
        assert curve.price(seconds=4).dps == pytest.approx(expected_direct, abs=0.01)
        assert curve.price(seconds=8).dps == pytest.approx(expected_direct + 5, abs=0.01)
        assert curve.price(warmup=4, seconds=8).dps == pytest.approx(expected_direct + 10, abs=0.01)
        assert curve.price(seconds=14, active_window=4, gap=6).dps == pytest.approx(expected_direct, abs=0.01)


def replace_event(ev, n):
    return SimpleNamespace(**dict(vars(ev), stats=replace(ev.stats, current_rage=n)))
