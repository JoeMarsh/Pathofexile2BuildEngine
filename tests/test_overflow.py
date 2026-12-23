from dataclasses import replace

import pytest

from poe2_engine.charge_cycle import cycle
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_payments import _Pool
from poe2_engine.sim import _recover_life


def hit(amount, **kwargs):
    return dict(LifeLeechAmountPerHit=amount, LifeLeechDuration=1,
                LifeLeechOverflow=1, LifeLeechFullFactor=.2, **kwargs)


def test_crossing_full_does_not_reroll_a_running_instance():
    p = _Pool(100, 20)
    p.pay(10)
    p.hit(0, hit(30), "Life")
    p.advance(1)
    assert p.balance == pytest.approx(124)
    assert p.regenerated == pytest.approx(4)
    p.expire(1)
    p.hit(1, hit(50, LifeOnHit=40), "Life")
    p.advance(1)
    assert p.balance == pytest.approx(134)
    p.expire(2)
    p.advance(4)
    assert p.balance == pytest.approx(134)
    p.hit(6, hit(1000, LifeLeechAmountInstant=1000), "Life")
    assert p.balance == 150 and not p.effects


def test_full_leech_retention_is_not_an_overflow_grant():
    p = _Pool(100, 0)
    p.hit(0, dict(LifeLeechOnFull=1, LifeLeechAmountPerHit=20, LifeLeechDuration=1), "Life")
    p.advance(.5)
    assert p.balance == 100 and p.rate == 20
    p.pay(25)
    p.advance(.5)
    assert p.balance == 85


def test_cold_life_cycle_and_tail_across_mana_wait(monkeypatch):
    monkeypatch.setattr("poe2_engine.charge_cycle.REFILL_PAUSE", 0.)  # The numbers below are easier to follow without it.
    s = replace(BuildStats.from_dict({}), life=100, average_burst_hits=1, speed=2,
                hit_chance=100, removable_frenzy=1, mana_unreserved=100, mana_regen=10, mana_cost=20)
    main = GroupWitness(1, "Main", "Strike", recovery=hit(100))
    source = GroupWitness(2, "Charge", "Generate", weapon_set=1, speed=2,
                          hit_chance=100, frenzy_on_parried_consumption=1)
    paid = cycle(s, source, 0, main=main)
    assert paid.period == 2 and paid.life_overflow == 20 and paid.life_overflow_limit == 50
    assert not cycle(s, source, 0, main=replace(main, recovery={})).life_overflow
    assert cycle(replace(s, life_cost=100), source, 0, main=main).error == "opening_life"


def test_sim_only_allows_eligible_leech_to_fill_extra_life():
    stats = BuildStats.from_dict(dict(lifeLeechOverflow=True, lifeLeechFullFactor=.2))
    assert _recover_life(stats, 90, 100, 60, 20) == 104
    assert _recover_life(stats, 120, 100, 100) == 120
    assert _recover_life(stats, 120, 100, -15) == 105
    assert _recover_life(stats, 120, 100, 400, 400) == 150
    assert _recover_life(BuildStats.from_dict({}), 90, 100, 100, 100) == 100


def test_paid_recovery_does_not_bank_on_hit_or_discount_surplus_twice():
    from poe2_engine.charge_cycle import encounter_stats

    stats = BuildStats.from_dict(dict(lifeLeechOverflow=True, lifeLeechFullFactor=.2))
    pay = dict(attack=1., period=2., life=30., mana=0., life_recovered=40., life_overflow=10.)
    priced = encounter_stats(stats, pay, 100.)
    assert _recover_life(priced, 100, 100, 50, 2 * priced.life_leech_rate) == 110
    assert _recover_life(priced, 100, 100, 5, 2 * priced.life_leech_rate) == 105
    no_bank = encounter_stats(stats, dict(pay, life_overflow=0.), 100.)
    assert _recover_life(no_bank, 100, 100, 40, 40) == 100


def test_repeated_payment_banks_only_earned_surplus_and_stops_in_a_gap():
    from poe2_engine.overflow_replay import replay_life
    stats = replace(BuildStats.from_dict({}), life=100, average_burst_hits=1, hit_chance=100)
    main = GroupWitness(1, "Main", "Strike", recovery=hit(100))
    pay = dict(attack=1., setup=0., swap=0., life=0., period=1., recovery_skill="")
    result = replay_life(stats, main, pay, cycles=3, pause_after=1, pause=3.)
    assert result["after_cycle"] == [0, 20, 40]
    assert result["elapsed"] == 9 and result["maximum_surplus"] == 40
    fatal = replay_life(stats, main, pay, damage=100)
    assert fatal["failure"] == "incoming_damage" and not fatal["cycles"]
