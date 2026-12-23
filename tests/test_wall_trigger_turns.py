"""Several triggers set off Shield Wall in turn. Every expected number is worked out in the comment beside it."""
import itertools
import math
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine import official_credit
from poe2_engine.armour_cycle import price_armour
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.rotation_payments import replay_samples, simulate_payments
from test_armour_cycle import curves


STATS = BuildStats.from_dict(dict(life=4000, manaUnreserved=90000, speed=2, effectiveDPS=200, maximumRage=30))
WALL = GroupWitness(1, "Main", "Shield Wall", speed=2, hit_chance=100, duration=5, own_dps=200, mana_cost=10,
                    weapon_set=1)  # half a second to place, 100 damage each
SLAM = GroupWitness(2, "Detonator", "Sunder", speed=.5, hit_chance=100, own_dps=25, mana_cost=15, weapon_set=1)
TOTEM = GroupWitness(2, "Detonator", "Shockwave Totem", speed=7, totem_duration=8, totem_attack_speed=.5,
                     totem_placement_time=.5, mana_cost=5, weapon_set=1)


def cry(index, name="Infernal Cry", cooldown=8., cast=.5, **changes):
    return replace(GroupWitness(index, "", name, speed=1 / cooldown, hit_chance=100, warcry_cast_time=cast, cooldown=cooldown,
                                stored_uses=1, mana_cost=20, weapon_set=1), **changes)


COUNTED = official_credit.cautious_rate


@pytest.fixture(autouse=True)
def every_wall_breaks(monkeypatch):
    """The expected numbers below are the clock alone. The counted share of the walls has a test of its own."""
    monkeypatch.setattr(official_credit, "cautious_rate",
                        lambda rule: 1.0 if rule == "shield_wall_slam_shatter" else COUNTED(rule))


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def price(gd, *groups, stats=STATS, **changes):
    return evaluate_paid_boss_cycle(gd.find_gem("Shield Wall"), [], stats, [WALL, *groups], gd, **changes)


def walls(main, *extras, stats=STATS, **changes):
    return [event[2] for event in simulate_payments(stats, WALL, main, 0, extras=extras, **changes)["events"]]


def minute(gd, *groups):
    """The final price of one minute on a boss."""
    def sample(rage, broken):
        return SimpleNamespace(ok=True, error="", main_skill_name="Shield Wall", active_weapon_set=1,
                               stats=replace(STATS, current_rage=rage), group_witnesses=[WALL, *groups])
    return replay_samples(gd, gd.find_gem("Shield Wall"), [], sample(0, False), sample, trials=2)


# 1. One trigger

@pytest.mark.parametrize("main, impacts", [
    (SLAM, [2.5 * n for n in range(1, 25)]),  # .5 s to place and 2 s to strike
    # The totem strikes 2, 4 and 6 s after its placement and is gone at 8. The next wall waits for the next totem.
    (TOTEM, [t for n in range(9) for t in (6.5*n + 2.5, 6.5*n + 4.5, 6.5*n + 6.5)]),
    (cry(2), [1 + 8 * n for n in range(8)]),
])
def test_one_trigger_keeps_its_clock_and_a_single_warcry_beside_it_adds_nothing(gd, main, impacts):
    assert walls(main) == pytest.approx([t for t in impacts if t <= 60])
    if main is TOTEM:
        return  # its clock is known, but nothing shows that it breaks the wall
    alone = price(gd, main)
    assert alone.shatter_group_index == 2 and alone.shatter_extras == () and alone.shatter_gain == 1
    if main.warcry_cast_time:
        return
    one = price(gd, main, cry(3))
    assert one.shatter_extras == () and one.realized_paid_dps == alone.realized_paid_dps
    assert "extra_triggers" not in minute(gd, main, cry(3))


def test_the_minute_pays_each_wall_and_each_own_strike_once(gd):
    # One cry: 8 walls of 100. A second one of the same kind sets off 8 more, a second later each.
    assert minute(gd, cry(2))["dps"] == pytest.approx(8 * 100 / 60)
    both = minute(gd, cry(2), cry(3, "Fortifying Cry"))
    assert both["dps"] == pytest.approx(16 * 100 / 60) and both["cycles"] == 16
    assert both["partner"] == "Infernal Cry" and both["extra_triggers"] == {"Fortifying Cry": 8}
    paid = price(gd, cry(2), cry(3, "Fortifying Cry"))
    assert paid.shatter_extras == (3,) and paid.shatter_gain == 2
    assert paid.realized_paid_dps == pytest.approx(2 * price(gd, cry(2)).realized_paid_dps)
    # The slam strikes for 25 / .5 = 50 and only at its own walls. A warcry brings its trigger, no damage of its own.
    groups = SLAM, cry(3), cry(4, "Fortifying Cry", 6.)
    trace = simulate_payments(STATS, WALL, SLAM, 0, extras=groups[1:])
    total, own = len(trace["events"]), len(trace["events"]) - len(trace["extra_triggers"])
    assert 24 < total and own < 24
    assert minute(gd, *groups)["dps"] == pytest.approx((total * 100 + own * 50) / 60)
    assert price(gd, *groups).shatter_gain == pytest.approx((total * 100 + own * 50) / (24 * 150))
    # Only his own strikes give back Mana.
    slam = replace(SLAM, recovery={"ManaOnHit": 1})
    assert simulate_payments(STATS, WALL, slam, 0, extras=groups[1:])["instant"] == pytest.approx(own)


def test_the_turn_goes_to_the_earliest_impact(gd):
    # Sunder needs 2 s, a cry half a second. Both cries are ready at the start and again at 9 and 10.5,
    # so the slam strikes at 4.5 and 7. A third slam would land at 9.5, the wall and the first cry end at 9.5 too.
    first, second = cry(3, cooldown=8.5), cry(4, "Fortifying Cry", 9.)
    assert walls(SLAM, first, second, seconds=9.4) == pytest.approx([1, 2, 4.5, 7])
    # A cry that takes longer than the slam never comes first, and of two ready ones the quicker does.
    assert walls(SLAM, cry(3, cast=2.1), cry(4, "Fortifying Cry", cast=2.1)) == walls(SLAM)
    assert walls(cry(2, cast=.8), cry(3, "Fortifying Cry", cast=.3), seconds=3) == pytest.approx([.8, 2.1])
    # A cry with two uses spends both, the second comes back one cooldown after the first.
    assert walls(cry(2, stored_uses=2), seconds=18) == pytest.approx([1, 9, 17])
    twice = cry(3, "Fortifying Cry", stored_uses=2)
    assert walls(cry(2), twice, seconds=18) == pytest.approx([1, 2, 3, 9, 10, 17, 18])


# 2. Two equal warcries

@pytest.mark.parametrize("cooldown, cast, budget", list(itertools.product(
    (1.5, 4., 7.3, 8., 13.4), (.3, .5, .8), (90000, 300, 45))))
def test_two_equal_warcries_stay_between_one_of_them_and_one_with_half_the_cooldown(cooldown, cast, budget):
    stats = replace(STATS, mana_unreserved=budget, mana_regen=6)
    a, b = cry(2, cooldown=cooldown, cast=cast), cry(3, "Fortifying Cry", cooldown, cast)
    one, two = walls(a, stats=stats), walls(a, b, stats=stats)
    half = walls(replace(a, cooldown=cooldown / 2), stats=stats)
    assert len(two) >= len(one) and all(x <= y + 1e-6 for x, y in zip(two, one))
    # Both are ready at the start, the one with half the cooldown is ready once. That is one wall and no more.
    assert len(two) <= len(half) + 1
    if budget == 90000:
        long = [len(walls(*c, stats=stats, seconds=1200)) for c in ((a, b), (replace(a, cooldown=cooldown/2),))]
        assert long[0] <= long[1] + 1 and long[0] <= 1200 / (.5 + cast) + 1e-6


# 3. No credit

@pytest.mark.parametrize("changes", [
    dict(weapon_set=2), dict(is_meta=True), dict(trigger_rate=1.), dict(is_reservation=True),
    dict(mana_cost=90001), dict(rage_cost=10), dict(cooldown=0.), dict(warcry_cast_time=0.), dict(warcry_cast_time=5.1),
    dict(gem_name="Infernal Cry"), dict(gem_name="Ancestral Cry"), dict(gem_name="Ferocious Roar"),
])
def test_an_unusable_warcry_adds_nothing(gd, changes):
    alone, paid = price(gd, cry(2)), price(gd, cry(2), replace(cry(3, "Fortifying Cry"), **changes))
    assert paid.shatter_group_index == 2 and paid.shatter_extras == ()
    assert paid.shatter_gain == 1  # A group that is no trigger still takes its share of the time, as before.
    assert paid.realized_paid_dps == pytest.approx(
        alone.realized_paid_dps * (1 - paid.utility_overhead_frac), abs=.0051)  # prices end at two decimals
    assert price(gd, cry(2), cry(3, "Fortifying Cry")).shatter_extras == (3,)


def test_one_button_builds_and_other_skills_keep_their_price(gd):
    groups = cry(2), cry(3, "Fortifying Cry")
    paid = price(gd, *groups, one_button=True)
    assert paid.shatter_group_index == paid.realized_paid_dps == 0 and paid.shatter_extras == ()
    other = evaluate_paid_boss_cycle(gd.find_gem("Earthquake"), [], STATS, [WALL, *groups], gd)
    assert other.shatter_extras == () and other.shatter_gain == 1


def test_a_warcry_that_costs_more_than_it_brings_stays_out(gd):
    # 125 Mana for the minute: five walls with Sunder at 25 each for 150 damage. A cry takes 40 of it for 100 damage.
    stats = replace(STATS, mana_unreserved=125, mana_regen=.001)
    groups = SLAM, cry(3, mana_cost=30), cry(4, "Fortifying Cry", mana_cost=30)
    assert price(gd, *groups, stats=stats).shatter_extras == ()
    assert price(gd, *groups).shatter_extras == (3, 4)


def test_the_replay_keeps_the_slam_alone_if_its_broken_armour_pays_more(gd):
    # 125 Mana pay five walls with Sunder at 25, or two with Sunder and five with cries at 15. By damage on whole Armour
    # the turns win by 800 to 750, but Sunder strikes broken Armour for ten times as much.
    wall = replace(WALL, armour_break_per_hit=100, enemy_base_armour=100)
    cries = cry(3, mana_cost=5), cry(4, "Fortifying Cry", mana_cost=5)
    stats = replace(STATS, mana_unreserved=125, mana_regen=.001)

    def run(*groups):
        def sample(rage, broken):
            slam = replace(SLAM, consumes_armour_break=True, own_dps=250 if broken else 25)
            return SimpleNamespace(ok=True, error="", main_skill_name="Shield Wall", active_weapon_set=1,
                                   stats=replace(stats, current_rage=rage), group_witnesses=[wall, slam, *groups])
        if groups:
            paid = price(gd, SLAM, *groups, stats=stats)
            assert paid.shatter_extras == (3, 4) and paid.shatter_gain == pytest.approx(800 / 750)
        return replay_samples(gd, gd.find_gem("Shield Wall"), [], sample(0, False), sample, trials=2)

    alone, offered = run(), run(*cries)
    # Five walls of 100. A wall breaks the Armour for the next strike, but not in the second after a consumption.
    # So strikes 1, 3 and 5 bring 50 on whole Armour, 2 and 4 bring 500.
    assert alone["dps"] == pytest.approx((5 * 100 + 3 * 50 + 2 * 500) / 60, rel=1e-3)
    assert offered["dps"] == pytest.approx(alone["dps"], rel=1e-4) and "extra_triggers" not in offered


def test_native_costs_uses_and_disabled_groups():
    def group(name, **changes):
        return dict(changes, gems=[dict(name=name, level=15, quality=20)])
    spec = dict(classId=6, ascendancyId=0, level=90, nodes=[], includeGroupWitness=True, activeWeaponSet=1,
                mainSocketGroup=1, items=[dict(slot="Weapon 1", raw="Rarity: Normal\nWooden Club"),
                                          dict(slot="Weapon 2", raw="Rarity: Normal\nSplintered Tower Shield")])
    with closing(PoBWorker()) as worker:
        ev = worker.evaluate_spec(dict(spec, skills=[group("Shield Wall"), group("Infernal Cry"),
                                                     group("Fortifying Cry"), group("Seismic Cry", enabled=False)]))
        assert ev.ok, ev.error
        seen = {g.gem_name: g for g in ev.group_witnesses}
        assert "Seismic Cry" not in seen
        for name in ("Infernal Cry", "Fortifying Cry"):
            g = seen[name]
            assert g.stored_uses == 1 and g.cooldown > 0 and g.warcry_cast_time > 0 and g.mana_cost > 0
        assert not seen["Shield Wall"].warcry_cast_time


# 4. The filmed titan

FILM = [  # https://www.youtube.com/watch?v=FMKabMYBYjA, 12.45 to 106.3 s. Walls without a longer pause, by slam or cry
    (12.45, 21.05, 1, 5), (33.65, 33.65, 1, 0), (68.8, 71.6, 0, 2), (79.55, 86.2, 2, 3), (97.3, 97.3, 0, 1),
    (103., 106.3, 0, 3)]


def test_the_filmed_titan_gets_his_walls_and_no_more_than_his_hands_allow():
    # Right after a use the skill bar shows at most 8, 6 and 3 seconds. The digits drop the rest of a second.
    # The closest cry after another trigger comes 1.2 s later, shared here between the wall and the cry.
    cast = wall_dt = .6
    wall = replace(WALL, speed=1 / wall_dt)
    slam = replace(SLAM, gem_name="", speed=1 / cast)
    cries = [cry(3 + n, name, cooldown, cast) for n, (name, cooldown) in enumerate(
        (("Q", 9.), ("T", 7.), ("O", 4.)))]
    total = 0
    for first, last, slams, shouts in FILM:
        seconds = last - first + wall_dt + cast + .01
        def count(main, *extras):
            return len(simulate_payments(STATS, wall, main, 0, seconds=seconds, extras=extras)["events"])
        assert count(*cries) >= shouts
        both = count(slam, *cries)
        assert slams + shouts <= both <= seconds / (wall_dt + cast)
        total += both
        assert count(cries[0]) <= count(*cries) <= both
    minutes = (106.3 - 12.45) / 60
    assert sum(a + b for *_, a, b in FILM) == 18 and 18 / minutes == pytest.approx(11.5, abs=.05)
    assert total / minutes >= 12


# 5. Broken Armour

def test_walls_between_two_slams_ask_the_closed_rule(monkeypatch):
    # The first slam meets whole Armour (20), its wall breaks it (20). A cry sets off the wall at 4 s, the slam at 6 s
    # consumes the broken Armour (40) and its own wall meets the immunity (20).
    events = [(0, 1, 2, None), (2, 3, 4, None), (4, 5, 6, None)]
    options = dict(events=events, seconds=6, trials=1, overlap_hits=1)
    closed = price_armour(*curves(), by_warcry={1: 3}, **options)
    assert closed.dps * 6 == pytest.approx(20 + 20 + 20 + 40 + 20)
    assert closed.wall_fraction == 0 and closed.impact_fraction == .5
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *a, **k: rule == "armour_between_consumptions")
    proven = price_armour(*curves(), by_warcry={1: 3}, **options)
    assert proven.dps * 6 == pytest.approx(closed.dps * 6 + 20) and proven.wall_fraction == pytest.approx(1 / 3)
    # Slams alone, as before: each later slam meets broken Armour, no wall does.
    slams = price_armour(*curves(), **options)
    assert slams.dps * 6 == pytest.approx(20 + 20 + 3 * 20 + 20 + 20) and slams.wall_fraction == 0


def test_a_warcry_neither_strikes_nor_breaks_armour():
    options = dict(events=[(0, 1, 2, None), (2, 3, 4, None)], seconds=4, trials=1, overlap_hits=1)
    on, off = curves(generation=0)
    assert price_armour(on, off, **options).dps * 4 == pytest.approx(80)
    assert price_armour(on, off, by_warcry={1: 3}, **options).dps * 4 == pytest.approx(60)
    assert math.isclose(price_armour(on, off, by_warcry={0: 3, 1: 3}, **options).dps * 4, 40)


def test_the_guide_names_the_further_warcries(gd):
    from poe2_engine.guide_export import advice

    def boss(*groups):
        row = dict(stage=dict(skill="Shield Wall", pivotedFrom="", spiritGems=[]), selection={},
                   spec=dict(config={}, items=[], nodes=[]), rotation=minute(gd, *groups))
        return advice(gd, row, None, switch_at=0, target="Shield Wall", bench=None)["bossTip"]

    assert "Set off further walls" not in boss(cry(2))
    assert "Set off further walls with Fortifying Cry whenever they are ready." in boss(cry(2), cry(3, "Fortifying Cry"))


# 6. The registry pays the explosion

def closed_parts(monkeypatch, *parts):
    """Close the rule, or only the named ways to set off the wall. The rest of the registry stays as it is."""
    real = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda rule, part, **k: real(rule, part, **k) and not (
        rule == "shield_wall_slam_shatter" and (not parts or part in parts)))


CHARGE = replace(SLAM, gem_name="Shield Charge")


def test_every_tenth_wall_is_lost_time(gd, monkeypatch):
    full, full_trace = price(gd, SLAM), minute(gd, SLAM)
    monkeypatch.setattr(official_credit, "cautious_rate", COUNTED)
    assert COUNTED("shield_wall_slam_shatter") == 0.9
    paid, trace = price(gd, SLAM), minute(gd, SLAM)
    assert paid.realized_paid_dps == pytest.approx(0.9 * full.realized_paid_dps, rel=1e-3)
    assert 1 - paid.utility_overhead_frac == pytest.approx(0.9 * (1 - full.utility_overhead_frac), rel=1e-3)
    assert trace["dps"] < full_trace["dps"]


def test_nothing_shows_that_a_totem_breaks_the_wall(gd):
    assert price(gd, TOTEM).shatter_group_index == 0 and price(gd, TOTEM).realized_paid_dps == 0
    assert price(gd, TOTEM, cry(3)).shatter_group_index == 3


@pytest.mark.parametrize("trigger", [SLAM, CHARGE, cry(2)])
def test_without_the_rule_a_wall_that_somebody_must_break_pays_nothing(gd, monkeypatch, trigger):
    assert price(gd, trigger).realized_paid_dps > 0 and minute(gd, trigger)["dps"] > 0
    closed_parts(monkeypatch)
    paid = price(gd, trigger)
    assert paid.shatter_group_index == 0 and paid.duty_cycle_mult == 0 and paid.realized_paid_dps == 0
    assert minute(gd, trigger) is None


@pytest.mark.parametrize("trigger, part", [
    (SLAM, "slam"), (CHARGE, "shield_charge"), (cry(2), "warcry")])
def test_every_way_to_break_the_wall_is_its_own_part(gd, monkeypatch, trigger, part):
    closed_parts(monkeypatch, *{"slam", "shield_charge", "totem_slam", "warcry"} - {part})
    assert price(gd, trigger).shatter_group_index == 2
    monkeypatch.undo()
    closed_parts(monkeypatch, part)
    assert price(gd, trigger).realized_paid_dps == 0


def test_a_closed_trigger_leaves_the_wall_to_the_open_one(gd, monkeypatch):
    closed_parts(monkeypatch, "slam")
    both = price(gd, SLAM, cry(3))
    assert both.shatter_group_index == 3
    # The idle slam still costs its share of the hands, so it can only take from what the cry earns alone.
    assert 0 < both.realized_paid_dps <= price(gd, cry(3)).realized_paid_dps
