"""Reproduce the T15 exposure and reporting issues found in the Conquerors audit."""

from dataclasses import replace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.sim import (
    MAP_PROFILES,
    _apply_hit_damage,
    _chaos_hit_pool,
    _compute_exposure_profile,
    _mitigated_damage,
    simulate_map_run,
    simulate_map_suite,
)


def _stats(**changes):
    base = BuildStats.from_dict({
        "life": 4_000, "physMaxHit": 4_000, "minEleMaxHit": 4_000, "chaosMaxHit": 4_000,
        "mana": 500, "manaUnreserved": 500, "manaRegen": 400, "speed": 2, "manaCost": 100,
        "effectiveDPS": 50_000, "moveSpeedMod": 1.2,
    })
    return replace(base, **changes)


def _profile(**changes):
    base = MAP_PROFILES["waystone_t15_juiced"]
    quiet = replace(base, pack_dps_incoming=0, num_packs=10, num_rares=1,
                    boss_profile=replace(base.boss_profile, hp=1))
    return replace(quiet, **changes)


def test_constants_are_loaded_once_per_suite_and_refreshed_between_runs(monkeypatch):
    from poe2_engine import sim
    reads = []
    original = sim.load_game_constants

    def read():
        reads.append(1)
        return original()

    monkeypatch.setattr(sim, "load_game_constants", read)
    for count in (1, 2):
        simulate_map_suite(_stats(), profile=_profile(), runs=7)
        assert len(reads) == count


def test_rare_recovery_ticks_between_swings_but_cannot_revive_a_dead_character():
    profile = _profile(rare_hp=1_000_000, rare_burst_hit=2_000)
    # Isolate passive recovery from the active telegraph dodge policy.
    stats = _stats(cannot_dodge_roll=True)
    def run(st):
        return simulate_map_run(st, profile=profile, runs=8, seed=40, playstyle="hardcore")

    no_regen = run(stats)
    regen = run(replace(stats, life_regen=4000))
    frail = run(replace(stats, life_regen=4000, phys_max_hit=10, min_ele_max_hit=10, chaos_max_hit=10))
    assert no_regen.first_failure_counts["rare"] == 8
    assert regen.deathless_rate == 1
    assert frail.first_failure_counts["rare"] == 8
    assert regen.mana_starved_contacts == 0  # Can spend more than one full pool over 20s.
    assert run(replace(stats, mana_regen=0)).mana_starved_contacts > 0


def test_rare_rotation_uses_its_own_mana_cost_and_only_replaces_slower_damage():
    profile = _profile(rare_hp=1_000_000, rare_burst_hit=0)
    stats = _stats()
    def run(rare):
        return simulate_map_run(stats, profile=profile, rare_stats=rare, runs=1, seed=91)

    no_swap = run(None)
    assert no_swap == run(replace(stats, effective_dps=40_000))
    quick = run(replace(stats, effective_dps=200_000))
    expensive = run(replace(stats, effective_dps=200_000, mana_regen=0, mana_cost=400))
    assert quick.pack_clear_seconds < no_swap.pack_clear_seconds
    assert quick.mana_starved_contacts == 0
    assert expensive.mana_starved_contacts == 1
    assert expensive.pack_clear_seconds > quick.pack_clear_seconds


def test_pack_estimate_cannot_replace_the_same_skills_single_target_cycle():
    gem = load_game_data(auto_extract=False).find_gem("Ice Shot")
    profile = _profile(rare_hp=1_000_000, rare_burst_hit=0)
    stats = _stats(effective_dps=500_000)
    single = replace(stats, effective_dps=25_000)
    params = dict(profile=profile, main_gem=gem, runs=1, seed=91)
    pack_only = simulate_map_run(stats, **params)
    for clear in (None, gem):
        actual = simulate_map_run(stats, rare_stats=single, clear_gem=clear, **params)
        assert actual.pack_clear_seconds > pack_only.pack_clear_seconds + 20


@pytest.mark.parametrize("normal_es,max_hit", [(False, 24_000), (True, 32_000)])
def test_chaos_damage_reproduces_pob_max_hit_once(normal_es, max_hit):
    # 4k life, 4k ES, 75% chaos resistance.
    stats = _stats(energy_shield=4_000, chaos_max_hit=max_hit, chaos_not_double_es_damage=normal_es)
    pool = _chaos_hit_pool(stats, stats.life + stats.energy_shield)
    for raw, expected in ((max_hit - 100, 25), (max_hit, 0)):
        damage = _mitigated_damage(raw, max_hit, pool)
        _, _, life, _ = _apply_hit_damage(
            damage, 4_000, 0, 4_000, is_chaos=True, chaos_not_double_es_damage=normal_es
        )
        assert life == pytest.approx(expected)


def test_first_failure_counts_one_per_run_including_portals_and_timeouts():
    stats = _stats()
    lethal = _profile(rare_burst_hit=1_000_000)
    rep = simulate_map_suite(stats, profile=lethal, runs=14, playstyle="softcore")
    assert len(rep.per_scenario) == 7
    assert rep.first_failure_counts["rare"] == 14
    assert sum(rep.first_failure_counts.values()) == 14
    assert rep.completed_maps_per_elapsed_hour == 0
    assert all(r["first_failure_counts"]["rare"] == r["runs"] for r in rep.per_scenario.values())
    boss = replace(lethal.boss_profile, hp=100_000_000, timeout_seconds=0.5)
    timeout = simulate_map_run(stats, profile=_profile(num_rares=0, boss_profile=boss), runs=3)
    assert timeout.first_failure_counts["boss_timeout"] == 3
    assert timeout.first_failure_counts["boss_death"] == 0


def test_minion_windup_and_blocked_freeze():
    data = load_game_data()
    swarm = data.find_gem("Ravenous Swarm")
    slow = _compute_exposure_profile(_stats(minion_speed=1), swarm, 4)
    fast = _compute_exposure_profile(_stats(minion_speed=3), swarm, 4)
    assert fast["first_hit_s"] < slow["first_hit_s"]
    trap = data.find_gem("Freezing Trap")
    damage_only = _compute_exposure_profile(_stats(cannot_freeze=True, cold_dps=10_000), trap, 4)
    assert damage_only["cc_pack_frac"] == 0
    assert damage_only["cc_rare_frac"] == 0
