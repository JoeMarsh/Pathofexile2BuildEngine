from dataclasses import replace

import pytest

from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_optimizer import paid_debuff_cycle
from poe2_engine.verifier import periodic_wither


def test_periodic_wither_has_a_ramp_expiry_and_cap():
    aura = GroupWitness(2, "Reservation", "Pulse", is_reservation=True, wither_period=2, duration=3)
    # First pulse at 2 covers three seconds. The one at 4 covers only two.
    assert periodic_wither([aura], 6) == pytest.approx(5 / 6)
    assert periodic_wither([aura], 2) == 0
    assert periodic_wither([replace(aura, duration=30, wither_period=1)], 20) == pytest.approx(7.25)
    assert periodic_wither([replace(aura, weapon_set=2)]) == 0
    assert periodic_wither([replace(aura, is_reservation=False)]) == 0
    assert periodic_wither([replace(aura, wither_period=0)]) == 0


def spell():
    return GroupWitness(1, "Main", "Spell", speed=2, duration=4, mana_cost=10, included_in_full_dps=True,
                        own_dps=120, chaos_debuff_dps=100)


def stats():
    return BuildStats.from_dict({"effectiveDPS": 120, "manaUnreserved": 50, "manaRegen": 10})


def test_refresh_not_cast_speed_and_finite_payment():
    fast = paid_debuff_cycle(stats(), [spell()], False, 10)
    assert fast.cycle_mana == 30
    assert fast.realized_paid_dps == 95
    slow = paid_debuff_cycle(stats(), [replace(spell(), speed=1)], False, 10)
    assert slow.cycle_mana == 30
    assert slow.realized_paid_dps == 90
    empty = replace(stats(), mana_regen=0, mana_unreserved=10)
    once = paid_debuff_cycle(empty, [spell()], False, 10)
    assert once.cycle_mana == 10
    assert once.realized_paid_dps == 40
    assert paid_debuff_cycle(stats(), [replace(spell(), chaos_debuff_dps=0)], False) is None


def test_curse_delay_swap_and_placement_are_paid():
    curse = GroupWitness(2, "Curse", "Utility", speed=2, duration=20, mana_cost=5,
                         is_curse=True, weapon_set=2, curse_delay=1.5)
    plan = paid_debuff_cycle(stats(), [spell(), curse], False, 4)
    assert plan.cycle_mana == 15
    assert plan.switch_seconds == pytest.approx(0.36)
    assert plan.realized_paid_dps == pytest.approx((4 - 2.18 - 0.18 - 0.5) * 100 / 4)
    assert paid_debuff_cycle(stats(), [spell(), curse], True, 4).cycle_mana == 10


@pytest.mark.parametrize("factor", [1, 2, 3])
def test_one_funded_debuff_only_regardless_of_native_multiplier(factor):
    totem = GroupWitness(2, "Co-DPS", "Dependent", totem_placement_time=1, totem_duration=8,
                         included_in_full_dps=True, debuff_multiplier=factor, mana_cost=5)
    clear = GroupWitness(3, "Clear (Other)", "Other", mana_cost=10)
    s = replace(stats(), effective_dps=120 + factor * 10)
    plan = paid_debuff_cycle(s, [spell(), totem, clear], False, 4)
    assert plan.cycle_mana == 15
    assert plan.realized_paid_dps == pytest.approx((3.5 * 100 + 2.5 * 10) / 4)


def test_a_depleted_pool_is_not_reported_as_a_fully_funded_refresh():
    result = paid_debuff_cycle(replace(stats(), mana_regen=0, mana_unreserved=10), [spell()], False, 20)
    assert result.realized_paid_dps > 0
    assert 0 < result.mana_throttle_mult < 1
    impossible = paid_debuff_cycle(replace(stats(), mana_unreserved=9), [spell()], False, 20)
    assert impossible.realized_paid_dps == impossible.mana_throttle_mult == 0
    assert paid_debuff_cycle(stats(), [spell()], False, 20).mana_throttle_mult == 1
