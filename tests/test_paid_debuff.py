from dataclasses import replace

import pytest

from poe2_engine import proxy_rotation, rotation_optimizer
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


def test_a_change_of_weapon_set_or_skill_costs_no_time():
    # Client base_weapon_swap_duration_ms = 0, patch notes 0.3.0 "Swapping weapons is now instant".
    assert rotation_optimizer.WEAPON_OR_SKILL_SWAP_SECONDS == 0
    assert proxy_rotation.WEAPON_OR_SKILL_SWAP_SECONDS == 0
    curse = GroupWitness(2, "Curse", "Utility", speed=2, duration=20, mana_cost=5, is_curse=True, weapon_set=2)
    assert paid_debuff_cycle(stats(), [spell(), curse], False, 4) == paid_debuff_cycle(
        stats(), [spell(), replace(curse, weapon_set=1)], False, 4)


@pytest.mark.parametrize("swap", [0, 0.18])
def test_curse_delay_swap_and_placement_are_paid(monkeypatch, swap):
    monkeypatch.setattr(rotation_optimizer, "WEAPON_OR_SKILL_SWAP_SECONDS", swap)
    curse = GroupWitness(2, "Curse", "Utility", speed=2, duration=20, mana_cost=5,
                         is_curse=True, weapon_set=2, curse_delay=1.5)
    plan = paid_debuff_cycle(stats(), [spell(), curse], False, 4)
    assert plan.cycle_mana == 15
    assert plan.switch_seconds == pytest.approx(2 * swap)
    assert plan.realized_paid_dps == pytest.approx((4 - 2 - 2 * swap - 0.5) * 100 / 4)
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


@pytest.mark.parametrize("label", ["Ascendancy (Other)", "Item (Other)", "Setup (Other)"])
def test_skills_nobody_casts_in_the_fight_do_not_block_the_cycle(label):
    other = GroupWitness(2, label, "Other", speed=1, mana_cost=10, own_dps=50)
    assert paid_debuff_cycle(stats(), [spell(), other], False, 10).cycle_mana == 30
    assert paid_debuff_cycle(stats(), [spell(), replace(other, label="Co-DPS (Other)")], False, 10) is None


def test_a_depleted_pool_is_not_reported_as_a_fully_funded_refresh():
    result = paid_debuff_cycle(replace(stats(), mana_regen=0, mana_unreserved=10), [spell()], False, 20)
    assert result.realized_paid_dps > 0
    assert 0 < result.mana_throttle_mult < 1
    impossible = paid_debuff_cycle(replace(stats(), mana_unreserved=9), [spell()], False, 20)
    assert impossible.realized_paid_dps == impossible.mana_throttle_mult == 0
    assert paid_debuff_cycle(stats(), [spell()], False, 20).mana_throttle_mult == 1


def test_a_totem_that_feeds_on_a_debuff_pays_its_partner_and_every_placement():
    totem = GroupWitness(1, "Main", "Dark Effigy", speed=3, own_dps=60, mana_cost=5, included_in_full_dps=True,
                         debuff_multiplier=1, totem_duration=8, totem_placement_time=.5)
    fuel = GroupWitness(2, "Co-DPS", "Essence Drain", speed=2, own_dps=80, mana_cost=10, included_in_full_dps=True,
                        debuff_dps=100, debuff_duration=4)
    rich = replace(stats(), effective_dps=140, mana_unreserved=10_000)
    pay = lambda s, *groups, **kw: paid_debuff_cycle(s, list(groups), kw.get("one_button", False), 40)
    full, poor = pay(rich, totem, fuel), pay(replace(rich, mana_unreserved=50, mana_regen=2), totem, fuel)
    # 0.5 s of placement in 8 s, and everything else goes into the partner: 60 + 100 + 80 at most.
    assert 215 < full.realized_paid_dps < 240 and full.setup_uses == 5
    # Uncast Clear (Contagion) / Poison inflating PoB's debuff_multiplier to 2x MUST be divided out!
    inflated = pay(rich, replace(totem, own_dps=120, debuff_multiplier=2), fuel)
    assert inflated.realized_paid_dps == pytest.approx(full.realized_paid_dps)
    assert poor.realized_paid_dps < full.realized_paid_dps - 60, "130 mana buy few casts of 10"
    longer = pay(rich, totem, replace(fuel, debuff_dps=0))
    assert longer is None and pay(rich, totem) is None and pay(rich, totem, fuel, one_button=True) is None


def test_the_burn_of_the_partner_and_the_life_of_the_totem_come_from_preview():
    from contextlib import closing
    from poe2_engine.pob_runtime import PoBWorker
    group = lambda *names, **kw: dict(gems=[dict(name=n, level=20, quality=0) for n in names], includeInFullDPS=True, **kw)
    with closing(PoBWorker()) as worker:
        def witness(*groups):
            ev = worker.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], items=[], config={},
                                           mainSocketGroup=1, skills=list(groups)))
            assert ev.ok, ev.error
            return ev, {g.gem_name: g for g in worker.witness_groups()}
        _, both = witness(group("Dark Effigy"), group("Essence Drain"))
        assert both["Dark Effigy"].totem_duration == pytest.approx(8, rel=.01) and both["Dark Effigy"].debuff_multiplier >= 1
        assert both["Essence Drain"].debuff_dps > 0 and both["Essence Drain"].debuff_duration == pytest.approx(4, rel=.01)
        assert both["Essence Drain"].chaos_debuff_dps == 0, "the first part has no burn of its own"
        _, spark = witness(group("Dark Effigy"), group("Spark"))
        assert spark["Spark"].debuff_dps == 0
