"""Use small explicit hit traces to distinguish uptime and damage weighting."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.armour_cycle import ArmourState, price_armour
from poe2_engine.pob_runtime import GroupWitness
from poe2_engine.rage import RageAction, RageRules
from poe2_engine.rage_actions import RageSchedule


def hit(**kwargs):
    return GroupWitness(1, "Main", "Generator", speed=1, hit_chance=100, enemy_base_armour=100, **kwargs)


def test_refresh_partial_reapply_consume_and_expire():
    state = ArmourState(100)
    source = hit(armour_break_per_hit=50)
    assert not state.hit(0, source)
    assert not state.hit(14, source)
    assert state.first_break == 14
    assert state.hit(15, source)
    assert state.expiry == 29
    assert state.hit(26, hit(refreshes_armour_break=True, armour_break_duration=18.75))
    assert state.expiry == 41  # Refresh inherits the original 15s.
    assert state.hit(33, hit(consumes_armour_break=True))
    assert not state.hit(33, hit(consumes_armour_break=True))
    assert state.consumptions == 1
    assert not state.hit(34, source)
    assert not state.hit(49, source)
    assert state.amount == 50


def test_consumed_armour_cannot_be_broken_for_a_second():
    state = ArmourState(100)
    wall, slam = hit(armour_break_per_hit=120), hit(consumes_armour_break=True)
    assert not state.hit(0, wall)
    assert state.hit(2, slam)
    assert not state.hit(2, wall) and state.amount == 0, "the wall of the same instant breaks nothing"
    assert not state.hit(2.9, wall) and not state.fully_broken(2.9)
    assert not state.hit(3, wall) and state.fully_broken(3)


@pytest.mark.parametrize("order", [("slam", "wall"), ("wall", "slam")])
def test_a_wall_never_meets_broken_armour_when_each_slam_consumes_it(order):
    parts = dict(wall=hit(armour_break_per_hit=120), slam=hit(consumes_armour_break=True))
    state, met = ArmourState(100), dict(wall=0, slam=0)
    for use in range(40):
        for part in order:
            met[part] += state.hit(use * 1.5, parts[part])
    assert met["wall"] == 0 and met["slam"] >= 19


def test_refresh_inherits_duration_and_prevents_further_break_until_expiry():
    state = ArmourState(100)
    source = hit(armour_break_per_hit=110, breaks_below_zero=True, armour_break_duration=18.75)
    refresh = hit(refreshes_armour_break=True)
    assert not state.hit(0, source)
    assert state.hit(17, refresh)
    assert state.hit(23, source)
    assert state.amount == 110 and state.expiry == 35.75
    assert not state.hit(35.75, refresh)
    assert not state.hit(36, source)
    assert state.breaks == 2


def test_break_below_zero_and_native_rolls():
    import random
    state = ArmourState(100)
    src = hit(armour_break_per_hit=120, armour_break_min=60, armour_break_max=60,
              armour_break_crit_min=120, armour_break_crit_max=120, crit_chance=100, breaks_below_zero=True)
    rng = random.Random(1)
    assert not state.hit(0, src, rng)
    assert state.amount == 120
    assert state.hit(1, src, rng)
    assert state.amount == 200 and state.breaks == 1
    assert not state.fully_broken(16)


def curves(generation=100, accuracy=100, regen=0):
    wall = replace(hit(armour_break_per_hit=generation), hit_chance=accuracy)
    trigger = replace(hit(consumes_armour_break=True), index=2)
    ev = SimpleNamespace(active_weapon_set=1, group_witnesses=[wall, trigger])
    schedule = RageSchedule(RageRules(regen=regen), (RageAction(1, cost=10), RageAction(1, cost=10)),
                            (1, 2), (.5, .5), 1, "shatter")

    def build(mult):
        paid = SimpleNamespace(shatter_overlap=2, shatter_delayed_dps=5 * mult,
                               utility_overhead_frac=0, mana_throttle_mult=1)
        return SimpleNamespace(ev=ev, paid=paid, schedule=schedule, point=lambda n: (ev, paid),
                               _contribution=lambda pos, n: (20 if pos == 0 else 10) * mult)

    return build(2), build(1)


def test_per_probe_mana_downtime_is_removed_for_actual_timestamps():
    on, off = curves()
    off.paid.mana_throttle_mult = .5
    result = price_armour(on, off, events=[(0, 1, 2, 3)], seconds=4, trials=1)
    assert result.full_dps == result.zero_dps == result.dps == 35


@pytest.mark.parametrize("contacts", [1, 2, 3])
def test_segment_sensitivity_preserves_per_hit_damage(contacts):
    pair = curves(generation=0)
    result = price_armour(*pair, events=[(0, 1, 2, 3)], seconds=4, trials=1, overlap_hits=contacts)
    # One direct impact (20), delayed hit (10), and 20 per segment.
    assert result.dps * 4 == 30 + 20 * contacts


def test_remote_trigger_uses_native_shatter_period_without_player_contact():
    on, off = curves(generation=0)
    for curve in (on, off):
        curve.paid.shatter_cycle_seconds = 3
    trigger = off.ev.group_witnesses[1]
    trigger.totem_duration, trigger.speed = 8, 0
    trigger.rage_on_hit, trigger.armour_break_per_hit = 15, 100
    result = price_armour(on, off, events=[(0, 1, 2, None), (2, 3, 4, None)], seconds=4, trials=1)
    assert result.dps == 2 * 20 * 3 / 4
    assert result.mean_rage == result.breaks == 0


def test_consumption_uses_connected_hits_and_delayed_contacts():
    # First impact neutral, first segment breaks, second segment benefits.
    # Delayed hit consumes it before the next direct impact.
    result = price_armour(*curves(), events=[(0, 1, 2, 3), (2, 3, 4, None)], seconds=4, trials=1)
    assert result.wall_fraction == .5 and result.impact_fraction == 0 and result.delayed_fraction == 1
    assert result.first_break == 2 and result.consumptions == 1
    assert result.dps == 45 and result.full_dps == 65 and result.zero_dps == 32.5
    assert result.uptime == .25
    missed = price_armour(*curves(accuracy=0), seconds=4, trials=1)
    assert missed.first_break is None and missed.breaks == 0
    assert missed.dps == missed.zero_dps


def test_explicit_cadence_without_generation_and_gap_downtime():
    events = [(0, 1, 2, 5), (8, 9, 10, None)]
    result = price_armour(*curves(generation=0, regen=5), seconds=10, trials=1,
                          events=events, gaps=[(2, 8)])
    assert result.dps == result.full_dps == result.zero_dps == 12
    assert result.active_seconds == 4 and result.active_dps == 30
    assert result.wall_funded == result.impact_funded == .5
    assert result.mean_rage == pytest.approx((0 + 5 + 30 + 25) / 4)
    assert result.uptime == result.active_uptime == 0
    # A dropped eruption cannot consume. Full break survives a six-second gap.
    full = price_armour(*curves(), seconds=10, events=events, gaps=[(2, 8)])
    assert full.impact_fraction == .5 and full.delayed_fraction == 0
    assert full.active_uptime == .5 and full.uptime == .8
