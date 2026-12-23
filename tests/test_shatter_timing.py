"""Cold placements, independent contacts and manual cooldowns without adds."""
from contextlib import closing
from dataclasses import replace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.rage_actions import rage_schedule
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.rotation_payments import simulate_payments
from poe2_engine.shatter_timing import shatter_period


def _kit():
    stats = BuildStats.from_dict(dict(life=100, manaUnreserved=500, speed=2, effectiveDPS=200,
                                      maximumRage=30))
    wall = GroupWitness(1, "Main Skill", "Shield Wall", speed=2, hit_chance=100, duration=2,
                        own_dps=200, mana_cost=10, rage_on_hit=1)
    proxy = GroupWitness(2, "Detonator", "Shockwave Totem", speed=7, totem_duration=3,
                         totem_attack_speed=1, totem_placement_time=.25, mana_cost=5,
                         rage_on_hit=9, hit_chance=100, recovery={"ManaOnHit": 50}, own_dps=5000)
    return stats, wall, proxy


def test_paid_once_per_deployment_expiry_at_exact_tick_and_no_proxy_recovery():
    stats, wall, proxy = _kit()
    assert shatter_period(.5, 2, proxy, "totem") == (1.125, .5)
    trace = simulate_payments(stats, wall, proxy, 0, seconds=4.5)
    assert [t[2] for t in trace["events"]] == [1.25, 2.25, 3.5, 4.5]
    assert trace["trigger_times"]["placements"] == [0, 2.25]
    assert trace["spent"] == 50 and trace["instant"] == 0
    assert trace["ending_pool"] == 450
    assert all(t[0] < t[1] < t[2] for t in trace["events"])


def test_gap_expires_deployment_and_starvation_cannot_pay_from_future_hit():
    stats, wall, proxy = _kit()
    trace = simulate_payments(stats, wall, proxy, 0, seconds=7, active_window=1, gap=4)
    assert trace["trigger_times"]["placements"] == [0, 5.25]
    assert [t[2] for t in trace["events"]] == [1.25, 6.5]
    empty = simulate_payments(replace(stats, mana_unreserved=14), wall, proxy, 0)
    assert empty["blocked"] and not empty["events"] and not empty["spent"]
    with pytest.raises(ValueError):
        simulate_payments(stats, wall, replace(proxy, totem_duration=.75), 0)


def test_manual_cry_uses_activation_time_and_cooldown_without_bypass():
    stats, wall, _ = _kit()
    cry = GroupWitness(2, "", "Fortifying Cry", speed=.125, warcry_cast_time=.8,
                       cooldown=8, mana_cost=20, recovery={"ManaOnHit": 50})
    trace = simulate_payments(stats, wall, cry, 0, seconds=10)
    assert [t[2] for t in trace["events"]] == pytest.approx([1.3, 9.3])
    assert trace["trigger_times"]["placements"] == [.5, 8.5]
    assert trace["spent"] == 60 and trace["instant"] == 0
    assert shatter_period(.5, .4, cry, "warcry") is None


def test_unwitnessed_proxy_cannot_use_placement_rate_or_generate_player_rage(monkeypatch):
    from poe2_engine import official_credit
    gd = load_game_data(auto_extract=False)
    stats, wall, proxy = _kit()
    gem = gd.find_gem(wall.gem_name)
    def price(partner):
        return evaluate_paid_boss_cycle(gem, [], stats, [wall, partner], gd)
    assert not price(replace(proxy, totem_attack_speed=0)).shatter_group_index
    assert not price(replace(proxy, is_meta=True)).shatter_group_index
    assert not price(proxy).shatter_group_index, "nothing shows that a Totem's slam breaks the wall"
    real = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda rule, part, **k: part == "totem_slam" or real(rule, part, **k))
    paid = price(proxy)
    assert paid.shatter_group_index == 2
    assert paid.shatter_cycle_seconds == 1.125
    assert paid.realized_paid_dps == price(replace(proxy, own_dps=0)).realized_paid_dps
    schedule = rage_schedule(gem, stats, [wall, proxy], gd, paid=paid)
    assert schedule.weights == (1., 0.)
    assert schedule.cycle_seconds == pytest.approx(1.125 / 0.9), "every tenth wall is lost time"
    assert len(schedule.actions[1].hits) == 1


def test_native_slam_rate_is_independent_of_placement_and_cry_secondary():
    def group(name, *supports, active=1):
        return dict(mainActiveSkill=active, mainActiveSkillCalcs=active, gems=[
            dict(name=name, level=15, quality=20), *(dict(name=s, level=1) for s in supports)])
    spec = dict(classId=6, ascendancyId=0, level=90, nodes=[], includeGroupWitness=True,
                activeWeaponSet=1, mainSocketGroup=1,
                items=[dict(slot="Weapon 1", raw="Rarity: Normal\nWooden Club"),
                       dict(slot="Weapon 2", raw="Rarity: Normal\nSplintered Tower Shield")])
    with closing(PoBWorker()) as worker:
        def evaluate(*links, active=1):
            skills = [group("Shield Wall"), group("Shockwave Totem", *links, active=active),
                      group("Infernal Cry")]
            ev = worker.evaluate_spec(dict(spec, skills=skills))
            assert ev.ok, ev.error
            return ev.group_witnesses[1:3]
        plain, cry = evaluate()
        fast, _ = evaluate("Urgent Totems II")
        slam, _ = evaluate("Urgent Totems II", active=2)
        assert 0 < fast.totem_placement_time < plain.totem_placement_time
        assert fast.totem_duration >= 12
        assert fast.totem_attack_speed == pytest.approx(slam.speed)
        assert fast.totem_attack_speed == pytest.approx(plain.totem_attack_speed)
        assert fast.totem_attack_speed > 0 and fast.mana_cost > 0
        assert 0 < cry.warcry_cast_time < cry.cooldown
