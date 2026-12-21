"""Rare contacts use timed defensive actions and the selected rare skill."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine import sim
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats


def _stats(**changes):
    return replace(BuildStats.from_dict({
        "life": 4_000, "energyShield": 6_000, "mana": 500, "manaUnreserved": 500,
        "physMaxHit": 10_000, "minEleMaxHit": 10_000, "chaosMaxHit": 10_000,
        "effectiveDPS": 10_000, "speed": 2, "moveSpeedMod": 1.2,
    }), **changes)


@pytest.fixture()
def rare(monkeypatch):
    # Every rare swing is physical and heavy. At t=.76s then every 1.45s.
    rng = SimpleNamespace(random=lambda: 0.1, uniform=lambda a, b: (a + b) / 2)
    monkeypatch.setattr(sim.random, "Random", lambda _: rng)
    scenario = sim.MapScenario("control", "control", 1, "", ground_hazard_p=0, ambush_p=0)
    state = {}

    def boss(*_, initial_state, **kwargs):
        state.update(initial_state)
        return SimpleNamespace(elapsed_combat_seconds=0, deathless_rate=1.0, kill_rate=1.0)

    monkeypatch.setattr(sim, "simulate_boss_encounter", boss)

    def simulate(stats, *, seconds=3, burst=1_000, **kwargs):
        # Midpoint of rare HP roll is 1.05. No travel/recovery after kill.
        profile = replace(sim.MAP_PROFILES["waystone_t15_juiced"], num_packs=10,
                          distance_between_packs=0, pack_dps_incoming=0,
                          num_rares=1, rare_hp=stats.effective_dps * seconds / 1.05,
                          rare_burst_hit=burst)
        state.clear()
        report = sim.simulate_map_run(stats, profile=profile, scenario=scenario, runs=1,
                                      playstyle="hardcore", **kwargs)
        return report, dict(state)
    return simulate


def test_heavy_followup_dodge_costs_damage_time_and_cannot_prevent_opener(rare):
    st = _stats()
    dodge, active = rare(st, seconds=2.5)
    stand, passive = rare(replace(st, cannot_dodge_roll=True), seconds=2.5)
    assert active["es"] == 5000 and passive["es"] == 4000
    assert dodge.elapsed_seconds - stand.elapsed_seconds == pytest.approx(
        sim._build_telegraph_dodge_profile(st, None)[1])
    lethal, state = rare(st, burst=20_000)
    assert lethal.first_failure_counts["rare"] == 1 and not state


def test_convalescence_starts_after_cast_consumes_mana_and_prevents_interrupts(rare):
    st = _stats(life=8000, phys_max_hit=14000, active_buffs=["Convalescence"], es_recharge_rate=800, cannot_dodge_roll=True)
    probe = sim.ConvalescenceProbe(20, 2, 3.95, 30, legal_reservation=True, enabled_action=True)
    enabled, active = rare(st, seconds=2.5, burst=3500, _convalescence_probe=probe)
    disabled, passive = rare(replace(st, active_buffs=[]), seconds=2.5, burst=3500)
    assert enabled.pack_clear_seconds - disabled.pack_clear_seconds == pytest.approx(0.5)
    _, named = rare(st, seconds=2.5, burst=3500)
    assert named == passive
    assert active["mana"] == 480
    assert active["conv_cd"] == 30
    assert active["conv_uninterruptible"] == pytest.approx(3.95 - (3 - 1.26))
    assert active["es_recharge_delay"] == 0
    assert active["life"] == pytest.approx(8000 - (3500 - (2500 + 800 * (2.21 - 1.26))))
    assert active["es"] == pytest.approx(800 * (3 - 2.21))
    assert passive["es"] == 0 and passive["life"] < 8000


def test_ghost_dance_is_timed_and_refreshes_instead_of_stacking(rare):
    st = _stats(active_buffs=["Ghost Dance"], evasion=5000, evade_chance=1, cannot_dodge_roll=True)
    _, state = rare(st)
    assert state["ghost_shrouds"] == 1
    assert state["es"] == pytest.approx(4000 + 100 * (3 - 0.76))
    assert state["ghost_regen_timer"] == pytest.approx(4 - (3 - 2.21))


def test_rare_skill_replaces_pack_range_and_dodge_commitment(monkeypatch, rare):
    data = load_game_data(auto_extract=False)
    pack = data.find_gem("Ice Shot")
    main = data.find_gem("Cyclone")
    original = sim._build_telegraph_dodge_profile
    observed = []

    def record(st, gem, **kwargs):
        observed.append(gem)
        return original(st, gem, **kwargs)

    monkeypatch.setattr(sim, "_build_telegraph_dodge_profile", record)
    st = _stats()
    rare(st, main_gem=main, clear_gem=pack, rare_stats=replace(st, effective_dps=40_000))
    rare(st, main_gem=main, clear_gem=pack, rare_stats=replace(st, effective_dps=500))
    assert observed == [main, pack]


def test_convalescence_rare_requires_effective_cost_and_carries_only_paid_protection(rare):
    st = _stats(life=8000, phys_max_hit=14000, active_buffs=["Convalescence"], es_recharge_rate=800,
                cannot_dodge_roll=True, mana=24, mana_unreserved=24)
    probe = sim.ConvalescenceProbe(24, 2, 6.039, 30.03, legal_reservation=True, enabled_action=True)
    _, paid = rare(st, seconds=2.5, burst=3500, _convalescence_probe=probe)
    assert paid["mana"] == 0
    assert paid["conv_cd"] == 30.03
    assert paid["conv_uninterruptible"] == pytest.approx(6.039 - (3 - 1.26))
    for stats, action in ((replace(st, mana_unreserved=23), probe),
                          (st, replace(probe, enabled_action=False)), (st, None)):
        _, denied = rare(stats, seconds=2.5, burst=3500, _convalescence_probe=action)
        assert denied["conv_cd"] == denied["conv_uninterruptible"] == 0
