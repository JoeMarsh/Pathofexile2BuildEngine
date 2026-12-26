"""Check trap budgets independently of any ladder character."""
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from game_patch import since_1_0_1
from poe2_engine.data_extractor import load_game_data
from poe2_engine.hazard_rotation import hazard_actions, pack_hazard_stats, paid_hazards, spectral_damage
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.trigger_rotation import apply_granted_rotation


@pytest.fixture(autouse=True)
def full_rates(monkeypatch):
    """These tests are about limits and costs. The low rates of the rules have a test in test_trigger_rotation.py."""
    monkeypatch.setattr("poe2_engine.official_credit.cautious_rate", lambda _: 1.0)


def hazard(name, **kwargs):
    return GroupWitness(1, "", name, **kwargs)


def test_weighted_spectral_storage_consumed_once_per_eligible_hit():
    a = hazard("a", stored_impale_damage=40, impale_source_weight=0.5,
               impale_applications_per_hit=3, hit_chance=50)
    b = replace(a, stored_impale_damage=100, impale_source_weight=1)
    c = hazard("c", spectral_hit_multiplier=0.75, spectral_area_multiplier=0.45,
               impale_extractions_per_hit=2, average_damage=50, hit_chance=50)
    # Six actual stacks per second, 540 total stored. One extractor
    # per second consumes one stack on average after accuracy.
    assert spectral_damage([(a, 2), (b, 1), (c, 1)]) == pytest.approx((108, 1))
    assert spectral_damage([(a, 2), (b, 1), (c, 15)]) == pytest.approx((648, 6))
    assert spectral_damage([(a, 2), (replace(c, impale_chance=1), 1)]) == (0, 0)
    assert spectral_damage([(c, 100)]) == (0, 0)
    mixed = replace(c, impale_applications_per_hit=1, stored_impale_damage=40,
                    impale_source_weight=0.4, impale_extractions_per_hit=0.2)
    # 80% crit and 50% accuracy leave 0.1 eligible extraction per attack.
    assert spectral_damage([(mixed, 10)]) == pytest.approx((120, 1))


def test_meta_throws_share_one_action_but_pay_each_payload(monkeypatch):
    gd = SimpleNamespace(gems_by_name={k: SimpleNamespace(tags={"trap", "hazard"}) for k in ("meta", "d")})
    main = hazard("main", speed=1, action_rate=2, hazard_rearm_chance=135)
    child = hazard("a", speed=1, cooldown=1, mana_cost=2, average_damage=10, hazard_rearm_chance=50)
    other = replace(child, gem_name="b", hazard_rearm_chance=0)
    wrapper = hazard("meta", is_meta=True, action_rate=2, average_damage=999,
                     nested_hazards=[child, other, child])
    extra = replace(child, gem_name="d", action_rate=2)
    assert hazard_actions(gd, main, [wrapper, extra], False) == [(child, 1), (other, 1)]
    assert hazard_actions(gd, main, [wrapper, extra], True) == []
    assert hazard_actions(gd, main, [replace(wrapper, weapon_set=2)], False) == []
    proc = hazard("dart", own_dps=40, trigger_rate=2, mana_cost=3)
    ev = SimpleNamespace(ok=True, active_weapon_set=1, group_witnesses=[main, wrapper, proc],
                         stats=BuildStats.from_dict({"speed": 1, "effectiveDPS": 100, "manaCost": 5}))

    def observe(config, active):
        assert config["hazardTriggersPerSecond"] == pytest.approx(2.35), "the main trap alone, see test_traps_in_turn.py"
        return ev

    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda *_, **__: True)
    stats, _ = paid_hazards(gd, main, proc, ev, observe, False)
    assert stats.effective_dps == 140  # main already includes all rearms
    assert stats.effective_mana_drain_per_sec() == 11


def test_a_throw_spends_one_use_and_one_action_however_many_traps_it_places():
    gd = SimpleNamespace(gems_by_name={"b": SimpleNamespace(tags={"trap", "hazard"})})
    main = hazard("a", speed=2, action_rate=2, cooldown=0.5)
    b = hazard("b", speed=4, action_rate=2, cooldown=0.8, average_damage=1, trap_batch=2)
    assert not hazard_actions(gd, main, [b], False)
    assert not hazard_actions(gd, replace(main, speed=4, trap_batch=2), [b], False), "the main trap leaves no time"
    assert hazard_actions(gd, replace(main, cooldown=1), [b], False) == [(b, 1.0)]


def test_one_trap_of_the_main_throw_counts():
    """1.0.1 spreads the traps of a throw, so a calculator that lists all of them must not raise the damage."""
    one = hazard("main", speed=.5, action_rate=1, cooldown=2, average_damage=100, trap_batch=1)
    three = replace(one, speed=1.5, trap_batch=3)
    alone, listed = (BuildStats.from_dict(dict(effectiveDPS=d + 10, totalDPS=d)) for d in (50, 150))
    for pack in (False, True):
        assert pack_hazard_stats(alone, one, pack) is alone, "control: one trap a throw"
        assert pack_hazard_stats(listed, three, pack).effective_dps == pytest.approx(alone.effective_dps)


def test_short_pack_omits_late_rearms_from_hits_and_trigger_supply_only():
    main = hazard("main", speed=1, average_damage=100, hazard_rearm_chance=135, hazard_rearm_time=4)
    proc = hazard("proc", own_dps=15, trigger_rate=1, mana_cost=2)
    # 235 from hits, plus 10 from another source that cannot be scaled by rearms.
    st = BuildStats.from_dict({"speed": 1, "totalDPS": 235, "effectiveDPS": 245, "manaCost": 5})
    ev = SimpleNamespace(ok=True, active_weapon_set=1, group_witnesses=[main, proc], stats=st)
    # When hazard_rearm_time == 0 with rearm chance > 0, DEFAULT_REARM_TIME (0.75s) caps pack repeats to floor(1/0.75)=1.
    assert pack_hazard_stats(st, replace(main, hazard_rearm_time=0)).effective_dps == pytest.approx(210)
    assert pack_hazard_stats(st, replace(main, hazard_rearm_time=0.8)).effective_dps == pytest.approx(210)
    assert pack_hazard_stats(st, main).effective_dps == pytest.approx(110)

    def observe(config, active):
        assert config == {"hazardTriggersPerSecond": 1}
        return ev

    stats, _ = paid_hazards(None, main, proc, ev, observe, True, pack=True)
    assert stats.effective_dps == pytest.approx(125)
    assert stats.effective_mana_drain_per_sec() == 7
    assert st.effective_dps == 245
    assert stats.total_dps == st.total_dps == 235


def test_the_limit_removes_the_oldest_trap_of_the_main_skill(monkeypatch):
    main = hazard("main", speed=2, action_rate=4, average_damage=100, hazard_rearm_chance=100, hazard_rearm_time=4)
    st = BuildStats.from_dict({"speed": 2, "totalDPS": 400, "effectiveDPS": 410})
    # Two throws a second lie 2 x (0.4 + 4) = 8.8 traps. Five leave 4.2 / 8 of the repeats,
    # and Heavy Trap's 4.0s rearm delay decays moving-boss contact by WAIT / 4.0 = 0.25.
    assert pack_hazard_stats(st, replace(main, trap_limit=5), False).effective_dps == pytest.approx(
        410 - 200 * (1 - 0.25 * 4.2 / 8))
    assert pack_hazard_stats(st, replace(main, trap_limit=9), False).effective_dps == pytest.approx(
        410 - 200 * (1 - 0.25))
    assert pack_hazard_stats(st, main, False).effective_dps == pytest.approx(410 - 200 * (1 - 0.25))
    other = hazard("d", speed=1, cooldown=1, action_rate=4, average_damage=10, hazard_rearm_chance=100, hazard_rearm_time=4)
    gd = SimpleNamespace(gems_by_name={"d": SimpleNamespace(tags={"trap", "hazard"})})
    proc, seen = hazard("dart", own_dps=1, trigger_rate=1), []
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda *_, **__: True)
    for limit in (5, 11, 20):
        ev = SimpleNamespace(ok=True, active_weapon_set=1, stats=st, group_witnesses=[
            replace(main, trap_limit=limit), other, proc])
        paid_hazards(gd, ev.group_witnesses[0], proc, ev, lambda c, a: seen.append(c["hazardTriggersPerSecond"]) or ev, False)
    # The second trap is not thrown: its rule asks for a Trap weapon and leaves it no time beside two throws a second.
    assert seen == pytest.approx([2 + 0.25 * 4.2 / 4, 2 + 0.25 * 2, 2 + 0.25 * 2])


def test_preview_knows_the_trap_limit():
    """Five traps in patch 1.0.0, seven since patch 1.0.1."""
    base = 7 if since_1_0_1() else 5
    weapon = lambda *lines: {"slot": "Weapon 1", "raw": "\n".join(("Rarity: Normal\nHeavy Trap", f"Implicits: {len(lines)}", *lines))}
    with closing(PoBWorker()) as worker:
        for lines, limit in (((), base), (("+1 to Trap Limit",), base + 1)):
            ev = worker.evaluate_spec(dict(
                classId=2, ascendancyId=0, level=90, nodes=[], items=[weapon(*lines)], config={}, mainSocketGroup=1,
                skills=[{"gems": [{"name": "Freezing Trap", "level": 20}], "includeInFullDPS": True}], includeGroupWitness=True))
            assert ev.ok and ev.group_witnesses[0].trap_limit == limit


def test_native_rearm_interval_expiry_and_weapon_set_buffs():
    weapon = {"slot": "Weapon 1", "raw": (
        "Rarity: Normal\nHeavy Trap\nImplicits: 2\nTrap Rearm time is 4 seconds\n"
        "Traps have 100% Surpassing Chance to Rearm"
    )}
    skills = [
        {"gems": [{"name": "Freezing Trap", "level": 20}, {"name": "Rearm II", "level": 1}],
         "includeInFullDPS": True},
        {"gems": [{"name": "Ghost Dance", "level": 20}], "set1": False},
        {"gems": [{"name": "Wind Dancer", "level": 20}], "enabled": False},
        {"gems": [{"name": "Cluster Trap", "level": 20}, {"name": "Cooldown Recovery II", "level": 1}]},
    ]
    spec = dict(classId=2, ascendancyId=0, level=90, nodes=[], items=[weapon], skills=skills,
                config={"customMods": "+500 to Spirit"}, includeGroupWitness=True,
                activeWeaponSet=1, mainSocketGroup=1)
    with closing(PoBWorker()) as worker:
        base = worker.evaluate_spec(spec)
        assert base.ok, base.error
        assert {"Freezing Trap", "Rearm II", "Cluster Trap", "Cooldown Recovery II"} <= set(base.stats.active_buffs)
        assert not {"Ghost Dance", "Wind Dancer"}.intersection(base.stats.active_buffs)
        main = base.group_witnesses[0]
        assert (main.hazard_rearm_chance, main.hazard_rearm_time) == (135, 4)
        gd = load_game_data(auto_extract=False)
        solo, _ = apply_granted_rotation(worker, gd, gd.find_gem(main.gem_name), spec, base, pack=True)
        assert solo.stats.effective_dps == pytest.approx(base.stats.total_dps / 2.35)

        skills[1]["set1"] = True
        skills[0]["gems"].append({"name": "Delayed Reaction", "level": 1})
        late = worker.evaluate_spec(spec)
        assert late.ok, late.error
        assert "Ghost Dance" in late.stats.active_buffs
        assert late.stats.spirit_unreserved < base.stats.spirit_unreserved
        assert late.group_witnesses[0].hazard_rearm_chance == 0

        # A faster rearm can enable one expiry trigger, never a second.
        weapon["raw"] = weapon["raw"].replace("4 seconds", "1 second")
        early = worker.evaluate_spec(spec)
        assert early.ok, early.error
        main = early.group_witnesses[0]
        assert (main.hazard_rearm_chance, main.hazard_rearm_time) == (100, 2)
        assert early.stats.total_dps == pytest.approx(2 * late.stats.total_dps)
        assert pack_hazard_stats(early.stats, main).effective_dps == pytest.approx(late.stats.total_dps)


def test_rearmed_hazards_need_their_own_part_to_feed_the_triggered_skill(monkeypatch):
    main = hazard("main", speed=1, average_damage=100, hazard_rearm_chance=100, hazard_rearm_time=4)
    proc = hazard("proc", own_dps=15, trigger_rate=1)
    st = BuildStats.from_dict({"speed": 1, "totalDPS": 200, "effectiveDPS": 200})
    ev = SimpleNamespace(ok=True, active_weapon_set=1, group_witnesses=[main, proc], stats=st)
    seen = []

    def observe(config, active):
        seen.append(config["hazardTriggersPerSecond"])
        return ev

    for supported in ({"rearm"}, set()):
        monkeypatch.setattr("poe2_engine.official_credit.allowed",
                            lambda rule, part, supported=supported, **_: part in supported)
        stats, _ = paid_hazards(SimpleNamespace(gems_by_name={}), main, proc, ev, observe, True)
        # Heavy Trap 4.0s rearm decays moving-boss rearm hit rate by WAIT / 4.0 = 0.25 (100 + 25 + 15 = 140).
        assert stats.effective_dps == pytest.approx(140)
    assert seen == pytest.approx([1.25, 1.0])
