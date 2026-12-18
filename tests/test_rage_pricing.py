"""Exercise the path between resource timing, PoB pricing and export configuration."""
from types import SimpleNamespace

import pytest

from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine import rage_pricing as pricing
from poe2_engine.rotation_optimizer import PaidBossRotationMetrics
from poe2_engine.verifier import witness_earned_config


@pytest.fixture(scope="module")
def gd():
    from poe2_engine.data_extractor import load_game_data
    return load_game_data(auto_extract=False)


def event(rage, **extra):
    stats = BuildStats.from_dict(dict(speed=1, hitChance=100, currentRage=rage,
                                      effectiveDPS=(100+rage)*(2 if rage >= 10 else 1), **extra))
    return SimpleNamespace(stats=stats, ok=True, group_witnesses=[], active_weapon_set=1,
                           main_skill_name="Earthquake")


def test_stale_config_flag_and_kill_grants_cannot_power_a_boss(gd):
    gem = gd.find_gem("Earthquake")
    ev = event(0, canGainRage=True, rageOnKill=10, rageCost=10)
    cfg, _ = witness_earned_config({"multiplierRage": 30}, gem, [], [], ev.stats, game_data=gd)
    assert "multiplierRage" not in cfg
    assert pricing.price_spec(None, gd, gem, (), {}, ev) is None


def test_pricing_respects_activation_cut_and_preserves_every_other_flag(gd):
    gem = gd.find_gem("Earthquake")
    calls = []

    def probe(spec):
        cfg = spec["config"]
        assert cfg["conditionLeeching"] and cfg["enemyArmourBroken"]
        calls.append(cfg["multiplierRage"])
        return event(calls[-1], rageOnHit=5, rageCost=10)

    spec = {"config": {"conditionLeeching": True, "enemyArmourBroken": True, "multiplierRage": 7}}
    base = probe(spec)
    result = pricing.price_spec(SimpleNamespace(evaluate_spec=probe), gd, gem, (), spec, base,
                                pack=True, restore=True)
    assert spec["config"]["multiplierRage"] == calls[-1] == 7
    # Actions start with 0, 5, 10, 5, 10, ... across thirty pack visits.
    assert result.trace.mean < 10
    assert result.uptime(1) == pytest.approx(14/30)
    assert result.dps == pytest.approx((100 + 15*105 + 14*220)/30)
    assert result.factor == pytest.approx(result.dps/107)
    assert len(calls) <= 6


def test_native_rotation_can_fund_only_one_of_two_spenders(gd, monkeypatch):
    gem = gd.find_gem("Shield Wall")

    def probe(n):
        ev = event(n)
        ev.main_skill_name = gem.name
        ev.group_witnesses = [
            GroupWitness(i, "", name, hit_chance=100, speed=1, rage_on_hit=10, rage_cost=10,
                         own_dps=dmg*(2 if n >= 10 else 1))
            for i, name, dmg in [(1, gem.name, 50), (2, "Earthquake", 100)]]
        return ev

    def paid(gem, supports, stats, groups, gd, **opts):
        return PaidBossRotationMetrics(shatter_group_index=2, shatter_overlap=2,
                                       realized_paid_dps=groups[0].own_dps + groups[1].own_dps/2)
    monkeypatch.setattr(pricing, "evaluate_paid_boss_cycle", paid)
    curve = pricing.RageCurve(gd, gem, (), probe(30), probe)
    result = curve.price(seconds=60)
    assert result.uptime(1) == pytest.approx(29/30)
    assert result.uptime(2) == 0
    assert result.dps == pytest.approx(100 + 50*29/30)
    assert result.summary()["bonus_by_group"] == {"1": 0.9667, "2": 0.0}


def test_rejects_probes_that_did_not_apply_the_requested_stacks(gd):
    ev = event(30, rageOnHit=4, rageCost=10)
    curve = pricing.RageCurve(gd, gd.find_gem("Earthquake"), (), ev, lambda n: ev, pack=True)
    with pytest.raises(ValueError, match="Unverified"):
        curve.price()


def test_floor_does_not_request_unreachable_native_samples(gd):
    calls = []

    def probe(n):
        calls.append(n)
        assert n >= 5
        ev = event(n, minimumRage=5, rageOnHit=1)
        ev.stats.effective_dps = 100 + n
        return ev

    curve = pricing.RageCurve(gd, gd.find_gem("Earthquake"), (), probe(5), probe, pack=True)
    priced = curve.price(seconds=5)
    assert priced.dps == pytest.approx(107)
    assert min(calls) == 5


def test_inactive_groups_do_not_supply_rage_for_search(gd):
    gem = gd.find_gem("Earthquake")
    group = GroupWitness(1, "", gem.name, speed=1, hit_chance=100, rage_on_hit=5, weapon_set=2)
    assert pricing.snapshot_stacks(gem, event(0).stats, [group], weapon_set=1) == 0
    assert pricing.snapshot_stacks(gem, event(0).stats, [group], weapon_set=2) > 0


def test_challenger_respects_locks_and_does_not_modify_the_original(gd, monkeypatch):
    from poe2_engine import rotation_optimizer

    gem = gd.find_gem("Earthquake")
    spender = gd.find_gem("Rageforged II")
    replacement = gd.find_gem("Heavy Swing")
    spec = {"skills": [{"gems": [{"name": gem.name}, {"name": spender.name}]}]}
    report = SimpleNamespace(witnessed_config={"multiplierRage": 20},
                             freeze_duty_cycle=SimpleNamespace(can_freeze_pinnacle=False))
    args = (None, gd, gem, [spender], spec, None, report)
    assert pricing.alternative_support(*args, {spender.name}) is None
    monkeypatch.setattr(rotation_optimizer, "rescore_main_supports_for_witnessed_state",
                        lambda *a, **k: [spender, replacement])
    proposal, links = pricing.alternative_support(*args, set())
    assert links == [replacement]
    assert proposal["skills"][0]["gems"][1]["id"] == replacement.id
    assert proposal["config"]["multiplierRage"] == 0
    assert report.witnessed_config["multiplierRage"] == 20
    assert spec["skills"][0]["gems"][1]["name"] == spender.name


def test_burst_pays_mana_once_and_does_not_create_spurious_rage_downtime(gd):
    from dataclasses import replace
    from poe2_engine.rotation_optimizer import mana_sustainability_factor

    stats = replace(event(0).stats, speed=12, mana_cost=180, mana_per_second_cost=2160,
                    mana_regen=200, average_burst_hits=12, rage_regen=5, rage_cost=10)
    factor, spent = mana_sustainability_factor(stats.mana_cost, stats.speed, 1, False, stats)
    assert spent == pytest.approx(180)
    assert factor == 1
    paid = PaidBossRotationMetrics(mana_throttle_mult=factor)
    schedule = pricing.rage_schedule(gd.find_gem("Eviscerate"), stats, [], gd, paid=paid)
    assert schedule.cycle_seconds == pytest.approx(1)
    trace = pricing.simulate_rage(schedule.rules, schedule.actions, seconds=60)
    assert trace.actions[0].uses == 60
    assert trace.actions[0].eligible == pytest.approx(29/60)
