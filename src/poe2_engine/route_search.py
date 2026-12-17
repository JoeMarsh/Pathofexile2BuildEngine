"""Paired T15 route trials for endgame loadouts, isolated from training and leaderboard scores."""
from __future__ import annotations

import copy
from functools import lru_cache

from poe2_engine.data_extractor import load_game_constants
from poe2_engine.sim import MAP_PROFILES, RouteTotals, _simulate_interleaved_waystone_route

# Two independent batches. All candidates see the same layout order and contact rolls.
SEEDS = (71391, 987431)
RUNS_PER_ROUTE = 3


def _profile_route():
    """Offline fallback for installations lacking the optional Waystone benchmark pack."""
    mp = MAP_PROFILES["waystone_t15"]
    steps = []

    def step(kind, count, life, attack):
        steps.append({"index": len(steps) + 1, "kind": kind, "incoming_m": mp.distance_between_packs,
                      "enemies": [{"count": count, "life": life, "rarity": kind if kind != "pack" else "normal",
                                   "attack_test_min": attack * .65, "attack_test_max": attack}]})

    for i in range(mp.num_packs):
        step("pack", mp.mobs_per_pack, mp.mob_hp, mp.pack_dps_incoming / 2)
        if (i + 1) % (mp.num_packs // mp.num_rares) == 0:
            step("rare", 1, mp.rare_hp, mp.rare_burst_hit / 3)
    step("boss", 1, mp.boss_profile.hp, mp.boss_profile.base_phys_hit)
    return {"id": "T15 profile", "level": 79, "required_through": len(steps), "steps": steps}


@lru_cache(maxsize=1)
def routes():
    from poe2_engine.waystone_map_benchmark import load_waystone_map_pack

    try:
        pack = load_waystone_map_pack()
    except FileNotFoundError:
        return (_profile_route(),)
    selected = tuple(r for r in pack.routes_doc["routes"] if r["scenario"] == "t15")
    if not selected or any(r["level"] != 79 or not r["steps"] for r in selected):
        raise ValueError("Invalid neutral T15 routes")
    return selected


def _route_stats(probe, *, pack):
    st = copy.copy(probe["stats"])
    # The route sim pays actual mana usage and recovery at each contact. Preserve
    # Infernal Flame throttling, which the route simulator does not model.
    eta = 1 if st.has_infernal_flame or st.blood_magic else max(.15, probe["manaFactor"])
    st.effective_dps = probe["dps"] / eta
    if pack:
        # Shotgun pellets spent on one enemy can't also hit the entire group.
        st.effective_dps /= max(1, probe["overlap"])
        st.active_buffs = probe["packBuffs"]
    st.speed *= 1 - probe["overhead"]
    return st


def run_routes(gem, pack, boss, hardcore):
    """Use the boss probe of this exact candidate, never the bossing winner."""
    stats = _route_stats(pack, pack=True)
    boss_stats = _route_stats(boss, pack=False)
    totals = RouteTotals()
    constants = load_game_constants()
    rates = []
    for seed in SEEDS:
        elapsed, completions = totals.elapsed, totals.completions
        for idx, route in enumerate(routes()):
            _simulate_interleaved_waystone_route(
                stats, route, main_gem=gem, boss_stats=boss_stats, playstyle="hardcore" if hardcore else "softcore",
                runs=RUNS_PER_ROUTE, seed=seed + idx * 100003, stop_at_objective=True,
                rotation_accounted=True, totals=totals, pob_evade_enemy_level=79, constants=constants,
            )
        rates.append(round(3600 * (totals.completions - completions) / max(.001, totals.elapsed - elapsed), 5))
    return {
        "mapsPerHour": round(totals.maps_per_hour, 4), "mappingDps": round(totals.mapping_dps),
        "attempts": totals.attempts, "completed": totals.completions, "deathless": totals.deathless,
        "elapsed": round(totals.elapsed, 3), "combat": round(totals.combat, 3),
        "travel": round(totals.travel, 3), "boss": round(totals.boss, 3),
        "clearedHp": round(totals.cleared_hp), "batchRates": rates, "layouts": len(routes()),
    }


def rank_map_trials(gem, mapping, boss, hardcore):
    """Simulate all legal pairs and reject gains that disappear on the second batch."""
    if () not in mapping or () not in boss:
        return {}
    tested = {}
    for plan, probe in mapping.items():
        if plan not in boss:
            continue
        result = run_routes(gem, probe, boss[plan], hardcore)
        tested[plan] = dict(probe, route=result, value=result["mapsPerHour"])
    baseline = tested[()]["route"]
    for plan, probe in tested.items():
        report = probe["route"]
        # Keep weaker components available as ablations, including zero-completion runs.
        reason = ""
        if hardcore and report["deathless"] < report["attempts"]:
            reason = "Death in Hardcore"
        elif report["completed"] < baseline["completed"]:
            reason = "Fewer completions"
        elif report["mapsPerHour"] <= baseline["mapsPerHour"]:
            reason = "No speed gain"
        elif not all(a > b for a, b in zip(report["batchRates"], baseline["batchRates"])):
            reason = "Gain did not repeat"
        elif report["mapsPerHour"] < baseline["mapsPerHour"] * 1.005:
            reason = "Below 0.5% gain"
        probe["eligible"] = not reason
        probe["reason"] = reason
    return tested
