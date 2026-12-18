"""Use synthetic events to isolate Rage resource conservation and gating."""
from dataclasses import replace
import random

import pytest

from poe2_engine.rage import RageAction, RageHit, RageRules, simulate_rage


def _check_balance(report):
    net = (report.gain_per_second - report.overflow_per_second
           - report.loss_per_second - report.spend_per_second)
    assert report.end - report.start == pytest.approx(net * report.seconds, abs=1e-8)
    assert sum(a.spent for a in report.actions) == pytest.approx(report.spend_per_second * report.seconds)
    for action in report.actions:
        assert sum(action.distribution.values()) == pytest.approx(1 if action.uses else 0)


def test_spending_precedes_own_hits_and_gain_even_at_zero_offset():
    act = RageAction(1, cost=10, gain=4, hits=[RageHit(0, 6)])
    result = simulate_rage(RageRules(), [act], seconds=3)
    usage, = result.actions
    assert usage.distribution == {0: 1/3, 10: 2/3}
    assert usage.eligible == 2/3
    assert usage.spent == 20
    assert result.time_to_ten == 0
    assert result.time_to_cap is None
    assert result.end == 10
    _check_balance(result)


def test_skip_requires_affordability_and_threshold_includes_exact_cost():
    act = RageAction(1, cost=10, skip_chance=1)
    too_low = simulate_rage(RageRules(), [act], initial=9.99, seconds=2)
    assert too_low.actions[0].eligible == too_low.actions[0].skipped == 0
    funded = simulate_rage(RageRules(), [act], initial=10, seconds=2)
    assert funded.actions[0].eligible == 1
    assert funded.actions[0].skipped == 2
    assert funded.spend_per_second == 0


def test_mixed_spenders_share_one_balance_and_start_with_zero():
    first = RageAction(1, cost=10)
    second = RageAction(1, cost=10, hits=(RageHit(1, 10),))
    result = simulate_rage(RageRules(), [first, second], seconds=6)
    assert result.actions[0].distribution == {0: 1/3, 10: 2/3}
    assert result.actions[1].distribution == {0: 1}
    assert result.actions[0].spent == 20 and result.actions[1].spent == 0
    assert result.time_to_ten == 2
    assert result.end == 10
    _check_balance(result)


def test_hit_gate_shared_across_contacts_and_cycles_but_excludes_non_hits():
    hits = (RageHit(0, 4), RageHit(0, 20), RageHit(.499, 20), RageHit(.5, 4))
    act = RageAction(.6, gain=1, hits=hits)
    result = simulate_rage(RageRules(), [act], seconds=1.2)
    # Hits at 0, .5 and 1.099 succeed. Non-hit action grants are independent.
    assert result.hit_rate == pytest.approx(3 / 1.2)
    assert result.end == 30
    assert result.gain_per_second == pytest.approx(30 / 1.2)
    assert result.time_to_cap == pytest.approx(1.099)
    _check_balance(result)


def test_misses_and_zero_gain_do_not_consume_hit_window():
    hits = (RageHit(.2, 4, chance=0), RageHit(.2, 0, ignite_gain=1, ignite_chance=0),
            RageHit(.2, 4, ignite_gain=1, ignite_chance=1), RageHit(.2, 5))
    result = simulate_rage(RageRules(), [RageAction(1, hits=hits)], seconds=1)
    assert result.end == 5
    assert result.hit_rate == 1


def test_delayed_hits_can_land_during_a_later_action():
    build = RageAction(.4, hits=(RageHit(1.2, 10),))
    strike = RageAction(.8, cost=10)
    out = simulate_rage(RageRules(), [build, strike], seconds=2)
    assert out.actions[0].distribution == {0: .5, 10: .5}
    assert out.actions[1].eligible == .5
    assert out.actions[1].spent == 10
    assert out.end == 0  # Second impact falls outside the horizon.


@pytest.mark.parametrize(("duration", "left"), [(4, 20), (4.199, 20), (4.2, 19), (6, 10)])
def test_decay_ticks_after_delay_and_damage_resets_clock(duration, left):
    pause = [RageAction(.3)]
    result = simulate_rage(RageRules(), pause, initial=20, seconds=duration)
    assert result.end == left
    _check_balance(result)
    hit = simulate_rage(RageRules(), pause, initial=20, seconds=duration, damage_times=(3,))
    assert hit.end == 20


def test_passive_gain_overflow_warmup_and_first_passage_times():
    out = simulate_rage(RageRules(regen=2.5), [RageAction(1)], seconds=10, warmup=4)
    assert out.time_to_ten == 4 and out.time_to_cap == 12
    assert out.start == 10 and out.end == 30
    assert out.cap_fraction == .2
    assert out.actions[0].distribution[12] == .1  # 12.5 contributes 12 stacks.
    assert out.overflow_per_second == .5
    assert out.loss_per_second == 0
    _check_balance(out)


def test_boss_gaps_suppress_delayed_contacts_and_allow_loss():
    act = RageAction(1, hits=(RageHit(1, 10), RageHit(2, 10)))
    result = simulate_rage(RageRules(), [act], seconds=8, active_window=1, gap=6)
    assert result.active_seconds == 2
    assert result.actions[0].distribution == {0: 1}
    assert result.loss_per_second == 10 / 8
    assert result.gain_per_second == 20 / 8
    assert result.end == 10
    _check_balance(result)
    cut_short = simulate_rage(RageRules(), [act], seconds=2, active_window=1, gap=6)
    assert cut_short.active_seconds == 1
    assert cut_short.end == 10  # Final tick is still inside downtime.


def test_disable_decay_and_carry_initial_state_through_gap():
    out = simulate_rage(RageRules(loss=0), [RageAction(1)], initial=100,
                        seconds=4, warmup=2, active_window=1, gap=6)
    assert out.active_seconds == 0 and out.start == out.end == 30
    assert out.actions[0].distribution == {}
    _check_balance(out)


def test_random_skip_uses_local_seed_and_conserves_resources():
    act = RageAction(1, cost=10, skip_chance=.30, hits=(RageHit(1, 10),))
    state = random.getstate()
    result = simulate_rage(RageRules(), [act], seconds=200, warmup=1, trials=100, seed=13)
    usage, = result.actions
    assert usage.eligible == 1
    assert usage.skipped / usage.uses == pytest.approx(.30, abs=.015)
    assert result.spend_per_second == pytest.approx(7, abs=.15)
    assert random.getstate() == state
    usage.distribution.clear()  # Consumers cannot mutate the cached result.
    assert simulate_rage(RageRules(), [act], seconds=200, warmup=1, trials=100, seed=13).actions[0].distribution
    _check_balance(result)


def test_hit_limited_sustained_supply_is_lower_than_nominal_spend():
    first = RageAction(1, cost=10, skip_chance=.3)
    release = replace(first, hits=(RageHit(1, 4, .97), RageHit(1, 4, .97)))
    result = simulate_rage(RageRules(), [first, release], seconds=150, warmup=30, trials=128)
    assert 1.95 < result.gain_per_second <= 2
    assert result.actions[0].eligible > result.actions[1].eligible
    assert sum(a.eligible for a in result.actions) == pytest.approx(4/7, abs=.025)
    _check_balance(result)


@pytest.mark.parametrize("bad", [
    lambda: RageHit(-.01, 1),
    lambda: RageHit(.1, 1, chance=95),
    lambda: RageAction(0),
    lambda: RageAction(float("nan")),
    lambda: RageAction(1, skip_chance=30),
    lambda: RageRules(minimum=20, maximum=10),
    lambda: simulate_rage(RageRules(), []),
    lambda: simulate_rage(RageRules(), [RageAction(1)], gap=6),
])
def test_invalid_resource_inputs_fail_closed(bad):
    with pytest.raises(ValueError):
        bad()
