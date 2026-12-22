from dataclasses import replace

import pytest

from poe2_engine.charge_cycle import cycle, encounter_stats, independent_source, rage_loss_at, strike_times
from poe2_engine.pob_runtime import BuildStats, GroupWitness


@pytest.fixture
def verified(monkeypatch):
    from poe2_engine import official_credit
    real = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed",
                        lambda rule, *a, **k: rule == "greentusk_pair_refill" or real(rule, *a, **k))


def stats(**changes):
    original = replace(BuildStats.from_dict({}), life=1000, life_regen=100, mana_unreserved=200,
                       mana_regen=20, speed=6, hit_chance=100, average_burst_hits=12,
                       removable_frenzy=3, frenzy_duration=10)
    return replace(original, **changes)


def source(**changes):
    original = GroupWitness(index=2, label="", gem_name="Generator", weapon_set=3, speed=2,
                            hit_chance=100, counts_as_consuming_parried=True, applies_parried_on_hit=True,
                            frenzy_on_parried_consumption=3)
    return replace(original, **changes)


def test_the_pair_earns_nothing_before_its_rule_is_verified(monkeypatch):
    from poe2_engine import official_credit
    monkeypatch.setattr(official_credit, "allowed", lambda *a, **k: False)
    assert independent_source([source()]) is None


def test_trigger_requires_an_independent_contact(verified):
    assert independent_source([source()]) == source()
    for change in (dict(hit_chance=0), dict(speed=0), dict(trigger_rate=1),
                   dict(counts_as_consuming_parried=False), dict(applies_parried_on_hit=False), dict(is_minion=True),
                   dict(label="Clear"), dict(frenzy_on_parried_consumption=0)):
        assert independent_source([source(**change)]) is None


def test_setup_critical_buff_uses_only_unexpired_opportunities():
    from poe2_engine.charge_cycle import trigger_share
    assert trigger_share(10, 5, 4, [.5, 1, 5]) == pytest.approx((.19 + .1 + 0) / 3)
    assert trigger_share(100, 5, 4, [4.9, 5]) == .5
    assert trigger_share(0, 5, 3, [.5]) == 0
    assert trigger_share(7.45, 5, 3.637, [1]) == pytest.approx(1 - .9255**2)


def test_pay_once_per_burst_and_account_for_misses_and_both_swaps():
    build = stats(life_cost=100, rage_life_loss_on_use=60, mana_cost=10)
    paid = cycle(build, source(hit_chance=50, life_cost=10, mana_cost=5), .18)
    assert not paid.error
    assert (paid.uses, paid.setup, paid.attack, paid.swap) == (1, 1, 2, .36)
    assert paid.period == pytest.approx(3.36)
    assert (paid.life, paid.mana) == (180, 20)
    assert cycle(build, source(weapon_set=1), .18).swap == 0
    assert cycle(build, source(frenzy_on_parried_consumption=1, speed=.1), .18).error == "charge_expiry"
    assert cycle(build, source(), .18).setup == .5


def test_sustainable_period_and_transfer_into_encounter():
    build = stats(life_cost=300, life_regen=30, mana_cost=40)
    paid = cycle(build, source(), .18)
    assert paid.period == pytest.approx(10)
    sim = encounter_stats(build, vars(paid), 500)
    assert sim.effective_life_drain_per_sec() == pytest.approx(30)
    assert sim.effective_mana_drain_per_sec() == pytest.approx(4)
    assert cycle(replace(build, life_regen=0), source(), .18).error == "unsustainable_life"
    assert cycle(replace(build, life_cost=1000), source(), .18).error == "opening_life"


def test_leech_tail_and_burst_startup():
    build = stats(life_cost=100, life_regen=0, speed=2, average_burst_hits=1)
    main = source(recovery={"LifeUnreserved": 1000, "LifeLeechDuration": 1., "LifeLeechAmountPerHit": 100.})
    paid = cycle(build, source(), .18, main=main)
    assert not paid.error
    assert paid.period == pytest.approx(.5 + .36 + .5 + 1)
    assert cycle(replace(build, hit_chance=90), source(), .18, main=main).error == "unsustainable_life"
    assert strike_times(stats(burst_more_speed=100), 4, 2) == (3, 4)


def test_consumer_must_fund_itself_and_obey_cooldown():
    build = stats(life_cost=100, life_regen=0, total_dps=500, blood_loss_hit_dps=500)
    consumer = source(action_rate=2, cooldown=5, life_cost=10, blood_loss_consumed=1.,
                      blood_loss_consume_leech=.11, blood_loss_leech_duration=1.)
    paid = cycle(build, source(), .18, consumer=consumer)
    assert not paid.error and paid.life == 110 and paid.period == 5
    for change in (dict(life_cost=11), dict(hit_chance=90), dict(blood_loss_consumed=0)):
        assert cycle(build, source(), .18, consumer=replace(consumer, **change)).error == "unsustainable_life"


def test_rage_loss_uses_whole_steps():
    build = stats(life=2339, life_loss_percent_per_five_rage=1)
    assert [rage_loss_at(build, n) for n in (0, 4, 5, 30)] == [0, 0, 23, 140]


def test_periodic_boost_only_rearms_on_an_eligible_use():
    from poe2_engine.charge_cycle import periodic_share
    assert periodic_share(6, 6) == 1
    assert periodic_share(6, 3.08) == .5
    assert periodic_share(6, 3) == .5
    assert periodic_share(6, 2.99) == pytest.approx(1 / 3)
    assert periodic_share(6, 0) == 0
    assert periodic_share(0, 5) == 0
