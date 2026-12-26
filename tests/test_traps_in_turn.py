"""Two or more trap skills thrown in turn at a lone boss: time, mana, weapon and the trap limit are shared."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import GearPlan
from poe2_engine.granted_synergies import append_granted_groups
from poe2_engine.hazard_rotation import THROWS, WAIT, traps_in_turn, traps_on_boss
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.trigger_rotation import triggered_stats

RULE = "several_traps_in_turn"


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture
def rule(monkeypatch):
    """Open the rule at half a hit per throw, whatever the registry says today."""
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda name, *_, **__: name in (RULE, "dart_traps_on_hazards"))
    monkeypatch.setattr("poe2_engine.official_credit.cautious_rate", lambda name: 0.5 if name == RULE else 1.0)


def trap(name, **kw):
    return GroupWitness(**{**dict(index=2, label="", gem_name=name, speed=0.25, action_rate=2, cooldown=4, stored_uses=2,
                                  average_damage=1000, mana_cost=20, weapon_set=1, hit_chance=100), **kw})


MAIN = trap("Freezing Trap", index=1, own_dps=250, included_in_full_dps=True)
FIRE = trap("Fire Trap", average_damage=2000)


def case(*groups, **stats):
    return SimpleNamespace(ok=True, active_weapon_set=1, group_witnesses=list(groups), stats=BuildStats.from_dict({
        "speed": 0.25, "effectiveDPS": 250, "totalDPS": 250, "manaCost": 20, "manaUnreserved": 600, "manaRegen": 50,
        "equippedWeapon1Type": "Trap", **stats}))


def price(gd, ev, **kw):
    return triggered_stats(gd, gd.gems_by_name["Freezing Trap"], ev, None, **kw)


def test_second_trap_earns_its_hits_and_costs(gd, rule):
    paid, note = price(gd, case(MAIN, FIRE))
    assert paid.effective_dps == pytest.approx(0.25 * 0.5 * (1000 + 2000)), "half the throws of both hit the boss"
    assert paid.effective_mana_drain_per_sec() == pytest.approx((0.25 + 0.25) * 20)
    assert "Fire Trap" in note


def test_closed_rule_pays_the_main_trap_alone(gd, monkeypatch):
    ev = case(MAIN, FIRE)
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda name, *_, **__: name != RULE)
    assert price(gd, ev) == (replace(ev.stats, effective_dps=125), "")


def test_the_registry_opens_it_at_half_a_hit_per_throw(gd):
    paid, note = price(gd, case(MAIN, FIRE))
    assert paid.effective_dps == pytest.approx(0.25 * 0.5 * (1000 + 2000)) and "Fire Trap" in note


@pytest.mark.parametrize("groups,stats,kw", [
    ([MAIN], {}, {}),
    ([MAIN, FIRE], {"equippedWeapon1Type": "Dagger"}, {}),
    ([MAIN, FIRE], {"equippedWeapon1Type": ""}, {}),
    ([MAIN, replace(FIRE, action_rate=0)], {}, {}),
    ([MAIN, replace(FIRE, weapon_set=2)], {}, {}),
    ([MAIN, FIRE], {}, {"one_button": True}),
    ([MAIN, FIRE], {}, {"pack": True}),
    ([MAIN, replace(FIRE, gem_name="Fireball")], {}, {}),
])
def test_missing_prerequisite_earns_nothing(gd, rule, groups, stats, kw):
    ev = case(*groups, **stats)
    assert price(gd, ev, **kw) == (ev.stats if "pack" in kw else replace(ev.stats, effective_dps=125), "")


def test_no_trap_is_paid_twice(gd, rule):
    single = price(gd, case(MAIN, FIRE))[0].effective_dps
    assert price(gd, case(MAIN, FIRE, FIRE))[0].effective_dps == single
    # Preview already counts this one in the damage of the build, alone or inside Weaver's Trap.
    counted = replace(FIRE, included_in_full_dps=True)
    weaver = trap("Weaver's Trap", is_meta=True, average_damage=0, nested_hazards=[FIRE])
    for groups in ([counted], [counted, FIRE], [counted, weaver], [replace(weaver, included_in_full_dps=True), FIRE]):
        ev = case(MAIN, *groups)
        assert price(gd, ev) == (replace(ev.stats, effective_dps=125), "")
    assert price(gd, case(MAIN, weaver, FIRE))[0].effective_dps == single


def test_time_and_mana_are_shared(gd, rule):
    fast = [replace(FIRE, cooldown=0.5, speed=2, mana_cost=0), trap("Null Trap", cooldown=0.5, speed=2, mana_cost=0)]
    _, plan, _ = traps_in_turn(gd, MAIN, case(MAIN, *fast), False)
    assert [(w.gem_name, n) for w, n in plan] == [("Fire Trap", pytest.approx(THROWS - 0.25))], "the best trap first"
    slow = [replace(w, action_rate=0.3) for w in (MAIN, *fast)]
    _, plan, _ = traps_in_turn(gd, slow[0], case(*slow), False)
    assert sum(n for _, n in plan) <= 0.3 - 0.25 + 1e-9, "never more throws than the hands allow"
    # 60 seconds leave (600 / 60 + 0) - 5 mana for the second trap.
    _, plan, _ = traps_in_turn(gd, MAIN, case(MAIN, FIRE, manaRegen=0), False)
    assert [n for _, n in plan] == [pytest.approx(5 / 20)]
    _, plan, _ = traps_in_turn(gd, MAIN, case(MAIN, replace(FIRE, mana_cost=100), manaRegen=0), False)
    assert [n for _, n in plan] == [pytest.approx(5 / 100)]
    assert not traps_in_turn(gd, MAIN, case(MAIN, FIRE, bloodMagic=True), False)[1]


def test_a_faster_second_trap_does_not_pass_the_filmed_throws(gd, rule):
    main = replace(MAIN, action_rate=1)
    for speed in (0.5, 1, 2.5):
        quick = replace(FIRE, cooldown=0.4, speed=speed, action_rate=speed, mana_cost=0)
        _, plan, _ = traps_in_turn(gd, main, case(main, quick, replace(quick, gem_name="Null Trap")), False)
        assert 0.25 + sum(n for _, n in plan) <= THROWS + 1e-9, speed


def test_a_trap_with_one_use_waits_for_the_player(gd, rule):
    _, plan, _ = traps_in_turn(gd, MAIN, case(MAIN, replace(FIRE, stored_uses=1)), False)
    assert plan[0][1] == pytest.approx(1 / (4 + 0.5 / THROWS))


@pytest.mark.parametrize("limit", [5, 7])
def test_the_trap_limit_is_shared(gd, rule, limit):
    """The limit comes from the calculator: 5 in 1.0.0, more later."""
    main = replace(MAIN, speed=0.5, cooldown=2, trap_limit=limit, hazard_rearm_chance=100, hazard_rearm_time=12)
    other = replace(FIRE, hazard_rearm_chance=100, hazard_rearm_time=12)
    ev = case(main, other, speed=0.5, effectiveDPS=1000, totalDPS=1000)
    st, plan, events = traps_in_turn(gd, main, ev, False)
    kept = (limit - WAIT * 0.75) / (0.75 * 12)
    decay = WAIT / 12.0
    assert st.effective_dps == pytest.approx(1000 * 0.5 * 0.5 * (1 + kept * decay)), "the second trap pushes out traps of the first"
    assert [n for _, n in events] == [pytest.approx(0.5 * 0.5 * (1 + kept * decay)), pytest.approx(0.25 * 0.5)], "one hit for each second trap"
    free, _, _ = traps_in_turn(gd, replace(main, trap_limit=12), ev, False)
    assert free.effective_dps == pytest.approx(1000 * 0.5 * 0.5 * (1 + decay))


def test_one_trap_of_a_throw_counts_and_all_take_a_place(gd, rule):
    main = replace(MAIN, trap_limit=5, hazard_rearm_chance=100, hazard_rearm_time=8)
    ev = lambda other: case(main, other, effectiveDPS=1000, totalDPS=1000)
    one, plan, events = traps_in_turn(gd, main, ev(replace(FIRE, hazard_rearm_chance=100, hazard_rearm_time=8)), False)
    three = replace(FIRE, trap_batch=3, speed=0.75, hazard_rearm_chance=100, hazard_rearm_time=8)
    many, plan3, events3 = traps_in_turn(gd, main, ev(three), False)
    assert [n for _, n in plan3] == [n for _, n in plan] and events3[1][1] == events[1][1]
    decay = WAIT / 8.0
    assert many.effective_dps < one.effective_dps == pytest.approx(1000 - (0.5 - 0.5 * 0.25 * (1 + decay)) * 1000)


def test_traps_of_one_throw_count_by_radius_and_spacing(gd, rule, monkeypatch):
    wide = trap("Fire Trap", trap_batch=3, area_radius=24)
    assert traps_on_boss(wide) == 1, "unknown spacing, nothing for the extra traps"
    for spacing, radius, batch, expected in ((1.5, 24, 3, 3), (1.5, 24, 2, 2), (1.5, 24, 1, 1), (1.5, 10, 3, 1),
                                             (2.0, 24, 3, 1), (0.7, 24, 9, 5)):
        monkeypatch.setattr("poe2_engine.hazard_rotation.SPACING", spacing)
        assert traps_on_boss(replace(wide, area_radius=radius, trap_batch=batch)) == expected, (spacing, radius, batch)
    monkeypatch.setattr("poe2_engine.hazard_rotation.SPACING", 1.5)
    _, plan, events = traps_in_turn(gd, MAIN, case(MAIN, wide), False)
    assert events[1][1] == pytest.approx(plan[0][1] * 0.5 * 3), "three hits for one throw and one cost"


def test_a_burn_goes_on_when_the_next_throw_misses(gd, rule):
    burning = replace(MAIN, own_dps=1250, ignite_dps=1000, ignite_duration=8)
    paid, _ = price(gd, case(burning, effectiveDPS=1250))
    assert paid.effective_dps == pytest.approx(125 + 1000 * (1 - 0.5 ** 2)), "two throws in the eight seconds"
    # A burn that ends before the next throw is due pays like a hit.
    paid, _ = price(gd, case(replace(burning, ignite_duration=2), effectiveDPS=1250))
    assert paid.effective_dps == pytest.approx(1250 / 2)
    assert price(gd, case(burning, effectiveDPS=1250), pack=True)[0].effective_dps == 1250, "a pack stands in the trap"


def test_traps_in_the_listed_damage_miss_as_well(gd, rule):
    other = 0.25 * 2000 + 300  # hits of the Fire Trap and its Ignite, for which the wrapper names no duration
    weaver = trap("Weaver's Trap", is_meta=True, average_damage=0, nested_hazards=[FIRE], included_in_full_dps=True)
    own = replace(FIRE, own_dps=other, included_in_full_dps=True)
    for group in (weaver, own):
        paid, _ = price(gd, case(MAIN, group, effectiveDPS=250 + other))
        assert paid.effective_dps == pytest.approx((250 + other) / 2)
    minion = trap("Raging Spirits", own_dps=other, included_in_full_dps=True)
    assert price(gd, case(MAIN, minion, effectiveDPS=250 + other))[0].effective_dps == pytest.approx(125 + other)


def test_dart_traps_use_the_same_throws(gd, rule):
    dart = GroupWitness(3, "", "Dart Traps", own_dps=40, trigger_rate=0.25, hit_chance=100)
    asked = []

    def probe(config, _):
        asked.append(config["hazardTriggersPerSecond"])
        return case(MAIN, FIRE, dart)
    ev = case(MAIN, FIRE, dart)
    paid, note = triggered_stats(gd, gd.gems_by_name["Freezing Trap"], ev, probe)
    assert asked == [pytest.approx((0.25 + 0.25) * 0.5)], "only a trap that is set off fires darts"
    assert paid.effective_dps == pytest.approx(125 + 250 + 40), "the second trap is paid once"


@pytest.mark.parametrize("groups,stats,pack,is_open", [
    ([FIRE], {}, False, False),
    ([replace(FIRE, hazard_rearm_chance=100, hazard_rearm_time=4)], {}, False, False),
    ([FIRE], {}, True, False),
    # With the rule open the same traps earn nothing without the weapon, on a pack or when Full DPS holds them already.
    ([FIRE], {"equippedWeapon1Type": "Dagger"}, False, True),
    ([FIRE], {}, True, True),
    ([replace(FIRE, included_in_full_dps=True)], {}, False, True),
    ([trap("Weaver's Trap", is_meta=True, average_damage=0, included_in_full_dps=True, nested_hazards=[FIRE]), FIRE],
     {}, False, True),
])
def test_dart_traps_do_not_open_a_way_around_the_rule(gd, rule, monkeypatch, groups, stats, pack, is_open):
    """Dart Traps on the main trap are paid. The other traps add no damage, darts, Impales or costs to them."""
    if not is_open:
        monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda name, *_, **__: name != RULE)
    asked = []
    dart = GroupWitness(3, "", "Dart Traps", own_dps=40, trigger_rate=0.1, hit_chance=100,
                        spectral_hit_multiplier=1, average_damage=1, impale_extractions_per_hit=1)
    groups = [replace(g, stored_impale_damage=500, impale_source_weight=1, impale_applications_per_hit=1) for g in groups]
    ev = case(MAIN, *groups, dart, **stats)
    paid, note = triggered_stats(
        gd, gd.gems_by_name["Freezing Trap"], ev, lambda config, _: asked.append(config) or ev, pack=pack)
    assert asked == [{"hazardTriggersPerSecond": 0.25 if pack else 0.125}]
    assert paid.effective_dps == pytest.approx((250 if pack else 125) + 40)
    assert paid.effective_mana_drain_per_sec() == pytest.approx(0.25 * 20)
    assert "Fire Trap" not in note


def test_search_offers_two_traps_only_with_the_rule(gd, monkeypatch):
    def offered(main="Freezing Trap", level=95, one_button=False, skills=()):
        skills, gem = list(skills), gd.gems_by_name[main]
        append_granted_groups(gd, gem, GearPlan([], 0.0, "Trap", "ci_evasion_es"), [], level, 20, 20, one_button, skills)
        return [g["gems"][0]["name"] for g in skills]

    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda name, *_, **__: False)
    closed = offered()
    assert not {"Null Trap", "Fire Trap"} & set(closed)
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda name, *_, **__: name == RULE)
    assert offered() == [*closed, "Null Trap", "Fire Trap"]
    assert "Null Trap" not in offered(level=20), "too high a level"
    assert "Null Trap" not in offered(main="Lightning Arrow")
    assert not offered(one_button=True)
    full = [dict(label=str(n), gems=[dict(name=str(n))]) for n in range(9)]
    assert not {"Null Trap", "Fire Trap"} & set(offered(skills=full)), "no free skill slot"
