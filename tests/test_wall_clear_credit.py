from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.sim import PackClearOption, simulate_map_run
from poe2_engine.synergy import ComboPair, is_one_button_skill
from poe2_engine.trainer import _build_pack_clear_options


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


stats = BuildStats.from_dict(dict(life=4000, manaUnreserved=500, speed=2, effectiveDPS=500000))
wall = GroupWitness(1, "Main", "Shield Wall", speed=2, duration=5, own_dps=500000, weapon_set=1)
slam = GroupWitness(2, "Detonator", "Sunder", speed=1, own_dps=70000, weapon_set=1)


def choices(gd, groups, one=False):
    gem = gd.find_gem("Shield Wall")
    ev = SimpleNamespace(ok=True, stats=stats, group_witnesses=groups, active_weapon_set=1)
    pair = ComboPair(main_skill=gem.name, partner_skill="Sunder", mechanic="wall_shatter",
                     role="co_dps_payoff", include_partner_in_full_dps=True, rotation_dps_mult=.5)
    return _build_pack_clear_options(gem, ev, ev, combo_pair=pair, game_data=gd, one_button=one)


def test_no_wall_placement_credit_or_implicit_fallback(gd):
    gem = gd.find_gem("Shield Wall")
    assert not is_one_button_skill(gem, game_data=gd)[0]
    assert not choices(gd, [wall])
    assert not choices(gd, [wall, slam], one=True)
    for groups, one in (([], False), ([wall], False), ([slam], False), ([wall, slam], True)):
        paid = evaluate_paid_boss_cycle(gem, [], stats, groups, gd, one_button=one)
        assert paid.realized_paid_dps == paid.shatter_group_index == 0
    for opts in ([], [PackClearOption(kind, gem, stats) for kind in ("main", "combo", "partner")]):
        report = simulate_map_run(stats, gem, runs=1, pack_clear_options=opts)
        assert report.map_score == report.maps_per_hour == 0
        assert report.first_failure_counts == {"missing_paid_wall_shatter": 1}


@pytest.mark.parametrize("changes", [dict(speed=0), dict(is_meta=True), dict(weapon_set=2),
                                    dict(trigger_rate=2), dict(is_reservation=True),
                                    dict(gem_name="Comet", label="wall_shatter")])
def test_unearned_shatters(gd, changes):
    groups = [wall, replace(slam, **changes)]
    paid = evaluate_paid_boss_cycle(gd.find_gem("Shield Wall"), [], stats, groups, gd)
    assert paid.shatter_group_index == paid.realized_paid_dps == 0
    assert not choices(gd, groups)


@pytest.mark.parametrize("trigger", [slam, replace(slam, gem_name="Shield Charge"),
    GroupWitness(2, "", "Fortifying Cry", speed=.125, warcry_cast_time=.8, cooldown=8)])
def test_paid_triggers_survive(gd, trigger):
    paid = evaluate_paid_boss_cycle(gd.find_gem("Shield Wall"), [], stats, [wall, trigger], gd)
    assert paid.shatter_group_index == 2 and paid.realized_paid_dps > 0


def test_sunder_standalone_and_combo_remain_distinct(gd):
    opts = choices(gd, [wall, slam])
    assert {(o.mode, o.shatter_group_index) for o in opts} == {("partner", 0), ("combo", 2)}
    sunder = gd.find_gem("Sunder")
    assert sunder and PackClearOption("main", sunder, stats).eligible_for_clear()
    frost_wall = gd.find_gem("Frost Wall")
    # Frost Wall requires a crystal-breaking shatter partner to earn clear credit.
    assert frost_wall and not PackClearOption("main", frost_wall, stats).eligible_for_clear()
    assert PackClearOption("combo", frost_wall, stats, shatter_group_index=2).eligible_for_clear()


def test_witness_config_rejects_forced_or_socket_only_flags(gd):
    from poe2_engine.verifier import witness_earned_config

    gem = gd.find_gem("Shield Wall")
    key = "conditionShieldWallSlammed"
    for groups, one, expected in (([wall], False, False), ([wall, slam], True, False),
                                   ([wall, slam], False, True)):
        cfg, _ = witness_earned_config({key: True}, gem, [], [{"gems": [{"name": "Sunder"}]}],
                                       stats, groups, one_button=one, game_data=gd)
        assert bool(cfg.get(key)) is expected
