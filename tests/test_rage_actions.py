"""Use real skill types with synthetic PoB numbers to isolate Rage timing."""
from dataclasses import replace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rage import simulate_rage
from poe2_engine.rage_actions import rage_schedule
from poe2_engine.rotation_optimizer import PaidBossRotationMetrics


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def stats(**kw):
    return replace(BuildStats.from_dict(dict(speed=2, hitChance=100, effectiveDPS=100)), **kw)


def test_wall_uses_the_selected_partner_and_defers_generation_until_shatter(gd):
    wall = GroupWitness(1, "", "Shield Wall", speed=2, own_dps=100, hit_chance=100,
                        rage_on_hit=4, rage_cost=10, rage_skip_chance=30)
    slam = GroupWitness(4, "", "Earthquake", speed=1, own_dps=50, hit_chance=100,
                        rage_on_hit=9, rage_cost=10, rage_skip_chance=30)
    other = replace(slam, index=2, rage_on_hit=100)
    paid = PaidBossRotationMetrics(shatter_group_index=4, shatter_overlap=3,
                                   utility_overhead_frac=0.25, mana_throttle_mult=0.5)
    seq = rage_schedule(gd.find_gem("Shield Wall"), stats(), [wall, other, slam], gd, paid=paid)
    assert seq.indices == (1, 4)
    assert seq.weights == pytest.approx((0.75, 0.25))
    assert seq.cycle_seconds == pytest.approx(4)
    place, shatter = seq.actions
    assert not place.hits and place.cost == shatter.cost == 10
    assert shatter.skip_chance == place.skip_chance == 0.30
    assert [h.gain for h in shatter.hits] == [9, 4]
    assert all(h.offset == shatter.duration for h in shatter.hits)
    # Neither skill can pay from the first shared impact. Only one grant lands.
    trace = simulate_rage(seq.rules, seq.actions, seconds=4.01)
    assert trace.end == 9
    assert trace.spend_per_second == 0
    for opts in (dict(one_button=True), dict(pack=True), dict(weapon_set=2)):
        seq = rage_schedule(gd.find_gem("Shield Wall"), stats(), [wall, replace(slam, weapon_set=1)],
                            gd, paid=paid, **opts)
        assert seq.kind == "placement" and not seq.actions[0].hits


def test_delayed_contacts_keep_misses_and_obey_patch_capacity(gd):
    from poe2_engine.research_search import experiment

    gem = gd.find_gem("Earthquake")
    group = GroupWitness(1, "", gem.name, speed=1, rage_on_hit=1, hit_chance=90,
                         rage_on_ignite=2, ignite_chance=50, detonation_time=4, detonation_limit=2)
    seq_off = rage_schedule(gem, stats(), [group], gd)
    assert seq_off.indices == (1,)
    assert seq_off.weights == (1,)
    assert [[h.offset for h in a.hits] for a in seq_off.actions] == [[1]]
    with experiment({"own_second_part"}):
        seq = rage_schedule(gem, stats(), [group], gd)
        assert seq.indices == (1,)
        assert seq.weights == (1,)
        assert [[h.offset for h in a.hits] for a in seq.actions] == [[1, 5]]
        trace = simulate_rage(seq.rules, seq.actions, seconds=8)
        # Impact on seconds one and two fills both slots until seconds five and six.
        assert sum(p for _, p in trace.actions[0].detonation_probabilities) == pytest.approx(2/8)
        for action in seq.actions:
            for h in action.hits:
                assert (h.gain, h.chance, h.ignite_gain, h.ignite_chance) == (1, 0.9, 2, 0.5)
        no_limit = rage_schedule(gem, stats(), [replace(group, detonation_limit=0)], gd)
        assert len(no_limit.actions[0].hits) == 1


def test_pay_once_for_twelve_contacts_and_honour_the_hit_lockout(gd):
    st = stats(speed=12, average_burst_hits=12, rage_cost=10, rage_on_hit=3)
    seq = rage_schedule(gd.find_gem("Eviscerate"), st, [], gd)
    assert len(seq.actions) == 1 and seq.cycle_seconds == 1
    assert len(seq.actions[0].hits) == 12
    trace = simulate_rage(seq.rules, seq.actions, seconds=1, initial=10)
    assert (trace.spend_per_second, trace.hit_rate, trace.end) == (10, 2, 6)


def test_channel_release_and_sustained_channel_are_different(gd):
    st = stats(speed=2, rage_on_hit=2, rage_cost=10)
    channel = rage_schedule(gd.find_gem("Cyclone"), st, [], gd)
    assert channel.cycle_seconds == 4 and len(channel.actions[0].hits) == 8
    assert channel.actions[0].cost == 10
    pack = rage_schedule(gd.find_gem("Cyclone"), st, [], gd, pack=True)
    assert pack.cycle_seconds == 1 and len(pack.actions[0].hits) == 2
    stance = rage_schedule(gd.find_gem("Bloodied Blade"), st, [], gd)
    assert stance.cycle_seconds == 0.5
    arrow = GroupWitness(1, "", "Detonating Arrow", speed=2, max_stages=5, channel_time=0.5)
    seq = rage_schedule(gd.find_gem(arrow.gem_name), st, [arrow], gd)
    assert seq.cycle_seconds == 2.5
    assert len(seq.actions[0].hits) == 1 and seq.actions[0].hits[0].offset == 2.5


def test_setup_hits_only_exist_on_the_equipped_paid_sequence(gd):
    opener = GroupWitness(3, "Combo (Armour Breaker)", "Armour Breaker", speed=2, hit_chance=100,
                          weapon_set=1, rage_on_hit=3, armour_break_per_hit=60, enemy_base_armour=100)
    gem = gd.find_gem("Sunder")
    st = stats(speed=0.5, rage_cost=10)
    seq = rage_schedule(gem, st, [opener], gd, weapon_set=1)
    assert seq.kind == "armour" and seq.indices == (3, 3) + (1,) * 7
    assert sum(seq.weights) == pytest.approx(1)
    assert seq.weights[:2] == (0, 0)
    assert seq.cycle_seconds == 15
    assert seq.actions[0].hits[0].gain == 3
    for kwargs in (dict(weapon_set=2), dict(pack=True), dict(one_button=True)):
        seq = rage_schedule(gem, st, [opener], gd, **kwargs)
        assert seq.indices == (1,) and not seq.actions[0].hits


def test_clear_skill_uses_its_own_witness_and_never_earns_boss_kills(gd):
    clear = GroupWitness(5, "Clear", "Rending Dash", speed=1, rage_on_hit=2, hit_chance=90)
    boss = GroupWitness(1, "", "Cyclone", speed=3, rage_on_hit=8, rage_cost=10)
    gem = gd.find_gem(clear.gem_name)
    seq = rage_schedule(gem, stats(), [boss, clear], gd, pack=True, main_index=5)
    assert seq.indices == (5,) and seq.cycle_seconds == 1
    assert seq.actions[0].cost == 0 and seq.actions[0].hits[0].gain == 2
    seq = rage_schedule(gem, stats(can_gain_rage=True, rage_on_kill=20), [], gd)
    assert simulate_rage(seq.rules, seq.actions).end == 0
    assert rage_schedule(gem, stats(), [], gd) is None


def test_primer_and_payoff_are_weighted_by_actual_damage(gd):
    gem = gd.find_gem("Snipe")
    primer = GroupWitness(2, "Combo (Ice Shot)", "Ice Shot", speed=2, rage_cost=10)
    paid = PaidBossRotationMetrics(is_consume_payoff=True, primer_group_index=2,
                                   setup_uses=2, setup_seconds=1, primer_dps=100,
                                   payoff_seconds=2, switch_seconds=0.5, burst_payoff_hit=300)
    seq = rage_schedule(gem, stats(), [primer], gd, paid=paid)
    assert seq.indices == (2, 2, 1)
    assert seq.weights == (0.125, 0.125, 0.75)
    assert seq.cycle_seconds == 3.5
    assert [x.cost for x in seq.actions] == [10, 10, 0]
    # While the boss is still Frozen the main skill goes on without the bonus.
    longer = rage_schedule(gem, stats(), [primer], gd, paid=replace(paid, plain_seconds=2, plain_hit=100))
    assert longer.indices == (2, 2, 1, 1) and longer.cycle_seconds == 5.5
    assert longer.weights == (0.1, 0.1, 0.6, 0.2)
