from dataclasses import replace

import pytest

from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_payments import (
    _encounter_stats,
    action_costs,
    payment_pools,
    simulate_payments,
)


def stats(**changes):
    base = BuildStats.from_dict(dict(life=101, manaUnreserved=100))
    return replace(base, **changes)


def action(**changes):
    return replace(GroupWitness(1, "Group", "Skill", speed=1, hit_chance=100, duration=2), **changes)


def test_blood_magic_preserves_one_life_and_never_borrows_a_future_hit():
    s = stats(blood_magic=True)
    wall = action(mana_cost=50, recovery={"LifeOnHit": 200})
    slam = action(life_cost=50)
    assert action_costs(s, wall) == action_costs(s, slam) == (0, 50)
    trace = simulate_payments(s, wall, slam, 0, seconds=4)
    assert len(trace["events"]) == 2
    assert trace["life_spent"] == trace["life_instant"] == 200
    assert trace["life_minimum"] == 1
    assert trace["spent"] == trace["ending_pool"] == 0
    reserved = replace(wall, recovery={"LifeUnreserved": 100, "LifeOnHit": 200})
    short = simulate_payments(s, reserved, slam, 0)
    assert short["blocked"] and not short["events"] and not short["life_spent"]


def test_mixed_payments_wait_for_both_pools_and_regenerate_together():
    s = stats(life=61, life_regen=10, mana_unreserved=60, mana_regen=5)
    cast = action(mana_cost=20, life_cost=30)
    trace = simulate_payments(s, cast, cast, 0, seconds=7)
    assert trace["events"] == [(0, 1, 2, None), (4, 6, 7, None)]
    assert trace["life_waiting"] == trace["waiting"] == 3
    assert trace["life_minimum"] == 1
    assert trace["life_spent"] == 120
    assert trace["spent"] == 80
    assert trace["life_ending_pool"] == 11
    assert trace["ending_pool"] == 15


def test_prepaid_curse_can_exhaust_a_non_regenerating_pool():
    cast = action(life_cost=40, mana_cost=10, recovery={"LifeOnHit": 200})
    trace = simulate_payments(stats(), cast, cast, .068, seconds=10, curse=action(life_cost=25))
    assert trace["stalled"] and not trace["events"]
    assert trace["refreshes"] == [0] and trace["life_waiting"] == 9
    assert trace["life_spent"] == 25 and trace["spent"] == 0
    assert trace["life_budget"] == 0


def test_only_strongest_life_leech_applies_and_filling_removes_all():
    _, life = payment_pools(stats(), action())
    assert life.pay(70)
    life.hit(0, {"LifeLeechAmountPerHit": 80, "LifeLeechDuration": 2}, "Life")
    life.hit(0, {"LifeLeechAmountPerHit": 60, "LifeLeechDuration": 1,
                 "LifeLeechAmountInstant": 10}, "Life")
    life.advance(1)
    assert life.leeched == 50 and life.instant == 10
    life.expire(1)
    assert life.time_to(101) == .25
    life.advance(.25)
    assert life.budget == 70 and not life.effects
    assert life.pay(70)
    life.advance(.75)
    assert life.balance == 31


def test_late_life_recovery_arrives_only_while_reachable():
    wall = action(life_cost=50)
    slam = action(life_cost=50, detonation_time=1, detonation_limit=1,
                  delayed_recovery={"LifeOnHit": 100})
    trace = simulate_payments(stats(), wall, slam, 0, seconds=5)
    assert trace["events"] == [(0, 1, 2, 3), (3, 4, 5, None)]
    missed = simulate_payments(stats(), wall, slam, 0, seconds=5, active_window=2, gap=2)
    assert missed["events"] == [(0, 1, 2, None)]
    assert missed["lost_impacts"] == 1 and missed["stalled"]
    assert not missed["life_budget"]


def test_encounter_uses_matched_cost_and_recovery_rates_without_duplicates():
    s = stats(life_regen=5, blood_magic=True, life_cost=99, mana_cost=60, life_per_second_cost=999,
              life_leech_rate=99, life_on_hit_rate=44, average_burst_hits=3)
    projected = _encounter_stats(s, dict(seconds=60, cycles=5, dps=100, life_capacity=90,
                                        wall_life_cost=40, slam_life_cost=30, curse_life_cost=10,
                                        life_spent=360, life_budget=100))
    assert projected.life == 90 and projected.life_regen == 5
    assert projected.effective_life_drain_per_sec() == pytest.approx(6)
    assert projected.life_leech_rate == pytest.approx(100 / 60)
    assert projected.life_on_hit_rate == projected.effective_mana_drain_per_sec() == 0


def test_mana_only_preserves_pressure_budget_and_ignores_full_life_clipping():
    cast = action(mana_cost=25, recovery={"LifeLeechAmountPerHit": 10, "LifeLeechDuration": 1})
    trace = simulate_payments(stats(), cast, cast, 0, seconds=4)
    assert trace["life_budget"] == 10
    assert trace["life_leeched"] == trace["life_spent"] == 0
    assert trace["spent"] == 100
