from dataclasses import replace

import pytest

from poe2_engine.charge_cycle import cycle, encounter_stats, independent_source, rage_loss_at, strike_times
from poe2_engine.pob_runtime import BuildStats, GroupWitness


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


def test_the_pair_earns_nothing_without_a_verified_rule(monkeypatch):
    from poe2_engine import official_credit
    monkeypatch.setattr(official_credit, "allowed", lambda *a, **k: False)
    assert independent_source([source()]) is None


def test_trigger_requires_an_independent_contact():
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


@pytest.fixture(scope="module")
def gd():
    from poe2_engine.data_extractor import load_game_data
    return load_game_data(auto_extract=False)


def test_only_spiral_volley_may_spend_all_charges_without_needing_them(gd):
    from poe2_engine.charge_cycle import may_spend_frenzy
    assert [g.name for g in gd.active_gems if g.tier > 0 and may_spend_frenzy(gd, g)] == ["Spiral Volley"]


def test_spiral_volley_is_charged_only_by_the_pair(gd):
    from poe2_engine.verifier import witness_earned_config
    volley = gd.find_gem("Spiral Volley")
    build = stats(speed=1.3, average_burst_hits=1, frenzy_capacity=3)
    pair = source(gem_name="Engage", weapon_set=2)

    def charges(st=build, groups=(pair,), **options):
        earned, _ = witness_earned_config({"useFrenzyCharges": True, "overrideFrenzyCharges": 3}, volley, [], [], st,
                                          group_witnesses=list(groups), game_data=gd, **options)
        assert bool(earned.get("useFrenzyCharges")) == bool(earned.get("overrideFrenzyCharges"))
        return earned.get("overrideFrenzyCharges")
    assert charges() == 3
    assert charges(replace(build, frenzy_capacity=2)) == 2, "no more than the character can hold"
    assert charges(groups=()) is None and charges(one_button=True) is None
    assert charges(replace(build, resonance_keystone=True)) is None, "Resonance turns them into Power Charges"
    assert charges(groups=[replace(pair, counts_as_consuming_parried=False)]) is None, "one sword is not enough"


def test_every_charged_volley_pays_for_its_own_refill(gd):
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
    volley = gd.find_gem("Spiral Volley")
    charged = stats(speed=1.25, average_burst_hits=1, effective_dps=1000, mana_regen=1000)
    main = GroupWitness(index=1, label="Main", gem_name=volley.name, speed=1.25)
    pair = source(gem_name="Engage", weapon_set=2)
    paid = evaluate_paid_boss_cycle(volley, [], charged, [main, pair], gd)
    # 0.8 s for the volley, 0.5 s for Engage and 0.36 s for both weapon swaps.
    assert paid.charge_cycle.period * (1 - paid.utility_overhead_frac) == pytest.approx(.8 + .5 + .36)
    assert paid.duty_cycle_mult == pytest.approx(.8 / paid.charge_cycle.period)
    plain = evaluate_paid_boss_cycle(volley, [], replace(charged, removable_frenzy=0), [main], gd)
    assert plain.charge_cycle is None and plain.duty_cycle_mult > paid.duty_cycle_mult


def test_room_for_the_pair_comes_from_rivals_and_then_a_mark(gd):
    from poe2_engine.charge_discovery import _clear_the_way
    group = lambda name, label="": {"label": label, "gems": [{"name": name}]}
    volley = gd.find_gem("Spiral Volley")
    small = [group("Spiral Volley"), group("Charge Regulation"), group("Barrage"), group("Sniper's Mark", "Mark (Sniper's Mark)")]
    names = lambda skills: [g["gems"][0]["name"] for g in _clear_the_way(gd, {"skills": skills}, volley)["skills"]]
    assert names(small) == ["Spiral Volley", "Sniper's Mark"], "a free slot keeps the Mark"
    full = [group("Spiral Volley"), *[group("Blink")] * 7, group("Sniper's Mark", "Mark (Sniper's Mark)")]
    assert names(full) == ["Spiral Volley", *["Blink"] * 7]
    assert len(small) == 4, "the build itself is not changed"
