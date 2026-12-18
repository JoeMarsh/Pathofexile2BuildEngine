"""Verify survival mechanics with controlled PoB outputs, independent of the ladder."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine import sim
from poe2_engine.pob_runtime import BuildStats


def _stats(**changes):
    base = BuildStats.from_dict(dict(
        life=4_000, mana=200, manaUnreserved=200, physMaxHit=4_000,
        minEleMaxHit=4_000, chaosMaxHit=4_000, speed=1,
        moveSpeedMod=1.2, effectiveDPS=100_000,
    ))
    return replace(base, **changes)


def _map(monkeypatch, stats, *, rare=None, rare_hp=1, burst=0):
    rng = SimpleNamespace(random=lambda: 0.1, uniform=lambda a, b: (a + b) / 2)
    monkeypatch.setattr(sim.random, "Random", lambda _: rng)
    result = {}

    def boss(*_, initial_state, **kwargs):
        result.update(initial_state)
        return SimpleNamespace(elapsed_combat_seconds=0, deathless_rate=1.0, kill_rate=1.0)

    monkeypatch.setattr(sim, "simulate_boss_encounter", boss)
    scenario = sim.MapScenario("control", "control", 1, "", ground_hazard_p=0, ambush_p=0)
    profile = replace(sim.MAP_PROFILES["waystone_t15_juiced"], num_packs=10,
                      distance_between_packs=0, pack_dps_incoming=0, mob_hp=1,
                      num_rares=1, rare_hp=rare_hp / 1.05, rare_burst_hit=burst)
    report = sim.simulate_map_run(stats, profile=profile, scenario=scenario, runs=1,
                                  playstyle="hardcore", rare_stats=rare)
    return report, result


def test_guaranteed_deflection_is_in_pob_maximum_hit(monkeypatch):
    # PoB MaximumHitTaken already reflects the guaranteed reduction. Do
    # not let a 4,000 MaximumHitTaken survive an otherwise lethal hit.
    st = _stats(deflect_chance=100, deflect_effect=40)
    assert sim._additional_deflect_chance(st) == 0
    report, state = _map(monkeypatch, st, rare_hp=100_000, burst=5_000)
    assert report.first_failure_counts["rare"] == 1 and not state
    # A conditional 40% reduction on this same roll does apply.
    partial = replace(st, deflect_chance=60)
    assert sim._additional_deflect_chance(partial) == pytest.approx(0.6)
    report, state = _map(monkeypatch, partial, rare_hp=100_000, burst=5_000)
    assert report.deathless_rate == 1 and state["life"] > 0


def test_life_paid_for_each_pack_and_active_rare_cycle(monkeypatch):
    # A burst of six strikes costs 20 once. Ten short packs require ten uses.
    st = _stats(life_cost=20, average_burst_hits=6, speed=6, life_per_second_cost=120)
    assert sim._life_payment(st) == pytest.approx((20, 20))
    _, state = _map(monkeypatch, st)
    assert state["life"] == pytest.approx(4_000 - 11 * 20)
    # Switching attacks also switches the cost. No second charge for the
    # first use of the two-second rare cycle.
    rare = _stats(effective_dps=200_000, mana_cost=50, blood_magic=True)
    _, state = _map(monkeypatch, st, rare=rare, rare_hp=400_000)
    assert state["life"] == pytest.approx(4_000 - 10 * 20 - 2 * 50)


def test_reduced_recovery_stress_accounts_for_life_spending():
    st = _stats(life_leech_rate=400)
    raw = sim.run_deterministic_hc_stress_test(st, None)
    paid = sim.run_deterministic_hc_stress_test(replace(st, life_cost=300), None)
    assert raw.details["reduced_recovery_ps"] == 248
    assert paid.details["reduced_recovery_ps"] == -52
    assert any(reason.startswith("weak_reduced_recovery") for reason in paid.failed_checks)


def test_boss_convalescence_takes_time_and_requires_resources():
    st = _stats(energy_shield=5000, active_buffs=["Convalescence"], es_recharge_rate=800)
    profile = replace(sim.BOSS_PROFILES["campaign_boss"], hp=1, hit_interval=10, slam_interval=10)

    def elapsed(mana, **changes):
        run = sim.simulate_boss_encounter(replace(st, **changes), profile, runs=1,
            initial_state={"es": 0, "mana": mana, "es_recharge_delay": 4})
        return run.elapsed_combat_seconds

    assert elapsed(20) == elapsed(19) + 0.5
    assert elapsed(20, es_recharge_rate=0) == elapsed(19)
