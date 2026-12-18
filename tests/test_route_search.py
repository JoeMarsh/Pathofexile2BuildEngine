import copy

import pytest

from poe2_engine import route_search
from poe2_engine.loadout_catalog import _route_valid
from poe2_engine.loadout_search import Edit, _ranked
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.sim import RouteTotals, _simulate_interleaved_waystone_route


def probe(dps=100_000, speed=2):
    stats = BuildStats.from_dict({
        "life": 4_000, "speed": speed, "physMaxHit": 10_000, "minEleMaxHit": 15_000,
        "chaosMaxHit": 10_000, "moveSpeedMod": 1.0, "manaUnreserved": 400,
    })
    return dict(stats=stats, dps=dps, manaFactor=1, overlap=1, overhead=0, packBuffs=[])


def route(distance=10):
    def step(idx, kind, count, life):
        return dict(index=idx, kind=kind, incoming_m=distance, enemies=[
            dict(count=count, life=life, attack_test_min=0, attack_test_max=0, rarity=kind)])
    return dict(id="fixed", level=79, required_through=3, steps=[
        step(1, "pack", 4, 10_000), step(2, "boss", 1, 200_000),
        step(3, "rare", 1, 30_000), step(4, "optional", 1, 999_999)])


def test_life_removed_per_combat_second_and_true_completed_maps_per_hour(monkeypatch):
    layouts = [route()]
    monkeypatch.setattr(route_search, "routes", lambda: layouts)
    pack = probe()
    boss = probe()
    report = route_search.run_routes(None, pack, boss, False)
    assert report == route_search.run_routes(None, pack, boss, False)
    assert report["completed"] == report["attempts"] == 6
    assert report["clearedHp"] == 6 * 70_000  # excludes boss, tail and overkill
    assert report["mappingDps"] == pytest.approx(report["clearedHp"] / report["combat"], rel=.001)
    assert report["elapsed"] == pytest.approx(report["travel"] + report["boss"] + report["combat"], abs=.002)
    assert report["mapsPerHour"] == pytest.approx(3600 * 6 / report["elapsed"], rel=.0001)
    assert _route_valid(report, report["mapsPerHour"])
    assert not _route_valid(report, 1111)
    assert not _route_valid(dict(report, mappingDps=1e9), report["mapsPerHour"])
    layouts[0] = route(distance=50)
    slower = route_search.run_routes(None, pack, boss, False)
    assert slower["mapsPerHour"] < report["mapsPerHour"]
    assert slower["mappingDps"] == report["mappingDps"]


def test_overkill_does_not_inflate_dps_and_failed_boss_costs_time(monkeypatch):
    monkeypatch.setattr(route_search, "routes", lambda: (route(),))
    normal = route_search.run_routes(None, probe(1e6), probe(), False)
    excess = route_search.run_routes(None, probe(1e9), probe(), False)
    assert normal == excess
    failed = route_search.run_routes(None, probe(1e9), probe(1), True)
    assert failed["mappingDps"] > 0 and failed["mapsPerHour"] == 0
    assert failed["clearedHp"] == failed["attempts"] * 40_000
    assert failed["boss"] == failed["attempts"] * 90
    assert _route_valid(failed, 0)
    # Pool the counters across successes and failures. The old weighted score
    # gives partial credit even on a timeout and cannot be used as throughput.
    totals = RouteTotals()
    stats = route_search._route_stats(probe(), pack=True)
    for damage in (1, 1e6):
        boss = route_search._route_stats(probe(damage), pack=False)
        rep = _simulate_interleaved_waystone_route(stats, route(), runs=1, boss_stats=boss,
                                                   rotation_accounted=True, totals=totals)
        if damage == 1:
            assert rep.maps_per_hour > 0 and rep.completed_maps_per_elapsed_hour == 0
            assert totals.elapsed < rep.avg_clear_seconds
    assert totals.completions == 1 and totals.attempts == 2
    assert totals.maps_per_hour == pytest.approx(3600 / totals.elapsed)


def test_route_uses_own_boss_and_never_credits_overlap_twice(monkeypatch):
    monkeypatch.setattr(route_search, "routes", lambda: (route(),))
    pack = probe()
    pack.update(manaFactor=.5, overlap=2, overhead=.25)
    original = copy.deepcopy(pack)
    st = route_search._route_stats(pack, pack=True)
    assert st.speed == 1.5
    assert st.effective_dps == 100_000
    assert route_search._route_stats(pack, pack=False).effective_dps == 200_000
    assert original == pack
    swap = (Edit("support", "Clear"),)
    choices = route_search.rank_map_trials(None, {(): probe(30_000), swap: probe(1e6)},
                                           {(): probe(1e6), swap: probe(5_000)}, False)
    assert choices[swap]["route"]["mappingDps"] > choices[()]["route"]["mappingDps"]
    assert choices[swap]["value"] < choices[()]["value"]
    assert not _ranked(choices)
    assert not route_search.rank_map_trials(None, {(): probe()}, {}, False)


def test_gains_need_both_batches_and_hardcore_requires_deathless(monkeypatch):
    fast, lucky, risky, incomplete = [(Edit("skill", name),) for name in ("fast", "lucky", "risky", "incomplete")]
    trials = {(): (10, 10), fast: (12, 12), lucky: (20, 9), risky: (14, 14), incomplete: (16, 16)}
    def fake_run(gem, pack, boss, hardcore):
        batches = pack["batches"]
        return dict(batchRates=batches, attempts=36, completed=35 if batches == (16, 16) else 36,
                    deathless=36 if batches[0] < 14 else 33, mapsPerHour=sum(batches)/2, mappingDps=150)
    monkeypatch.setattr(route_search, "run_routes", fake_run)
    probes = {k: {"batches": v} for k, v in trials.items()}
    sc = route_search.rank_map_trials(None, probes, probes, False)
    hc = route_search.rank_map_trials(None, probes, probes, True)
    assert _ranked(sc) == [risky, fast]
    assert _ranked(hc) == [fast]
    assert hc[lucky]["reason"] == "Death in Hardcore"
    assert sc[lucky]["reason"] == "Gain did not repeat"
    assert sc[incomplete]["reason"] == "Fewer completions"
    assert all("value" not in p for p in probes.values())


def test_without_optional_benchmark_pack(monkeypatch):
    from poe2_engine import waystone_map_benchmark
    def missing():
        raise FileNotFoundError()
    monkeypatch.setattr(waystone_map_benchmark, "load_waystone_map_pack", missing)
    route_search.routes.cache_clear()
    try:
        fallback, = route_search.routes()
        assert fallback["steps"][-1]["kind"] == "boss"
        result = route_search.run_routes(None, probe(1e6), probe(1e6), False)
        assert result["mappingDps"] > 0 and result["attempts"] == 6
    finally:
        route_search.routes.cache_clear()


def test_paired_route_refreshes_one_constants_snapshot_per_setup(monkeypatch):
    from poe2_engine import sim

    reads = []
    def constants():
        reads.append(1)
        return {"chaosEsDamageMult": 2.0}

    monkeypatch.setattr(sim, "load_game_constants", constants)
    monkeypatch.setattr(route_search, "routes", lambda: (route(), route()))
    for expected in (1, 2):
        trial = probe()
        trial["stats"].energy_shield = 2_000
        route_search.run_routes(None, trial, trial, False)
        assert len(reads) == expected


def test_route_payment_prices_pairs_bursts_and_held_channels_once():
    trial = probe(speed=6)
    st = trial["stats"]
    st.mana_cost = 30
    st.life_cost = 6
    st.average_burst_hits = 3
    trial["overhead"] = .25
    burst = route_search._route_payment(trial)
    assert burst.cost(.1) == (30, 6)
    assert burst.cost(2) == (90, 18)
    # One paid setup + payoff per two seconds. Neither utility nor the
    # original burst size should divide this witnessed rate a second time.
    trial.update(cycleRate=.5, cycleMana=50, cycleLife=10)
    assert route_search._route_stats(trial, pack=True).speed == .5
    pair = route_search._route_payment(trial)
    assert pair.cost(.1) == (50, 10)
    assert pair.cost(4) == (100, 20)
    # One-second hold. Pay startup + drain for actual contact only.
    st.mana_per_second_cost = 20
    st.life_per_second_cost = 4
    trial.update(holdSeconds=1, cycleRate=.75)
    assert route_search._route_stats(trial, pack=True).speed == 4.5
    channel = route_search._route_payment(trial)
    assert channel.cost(.4) == (36, 7.2)
    assert channel.cost(4) == (150, 30)
    st.blood_magic = True
    assert route_search._route_payment(trial).cost(4) == (0, 180)


def test_route_charges_actual_life_before_damage_and_mana_only_on_contact(monkeypatch):
    layout = route()
    enemy = layout["steps"][0]["enemies"][0]
    enemy.update(attack_test_min=100, attack_test_max=100)
    monkeypatch.setattr(route_search, "routes", lambda: (layout,))
    normal = route_search.run_routes(None, probe(), probe(), True)
    expensive = dict(probe(), cycleRate=1, cycleLife=3999, cycleMana=0)
    fragile = route_search.run_routes(None, expensive, probe(), True)
    assert normal["deathless"] == normal["attempts"]
    assert fragile["completed"] == fragile["clearedHp"] == 0
    # No extra danger from spending life when there is no incoming damage.
    enemy.update(attack_test_min=0, attack_test_max=0)
    assert route_search.run_routes(None, expensive, probe(), True)["completed"] == normal["attempts"]
    thirsty = dict(probe(), cycleRate=1, cycleLife=0, cycleMana=2_000)
    delayed = route_search.run_routes(None, thirsty, probe(), True)
    assert delayed["combat"] > normal["combat"]
