from types import SimpleNamespace
from dataclasses import replace
import json
import pytest

from poe2_engine.map_pool import AFFIXES, POOLS
from poe2_engine.map_device import PRESETS, generate_map, slots, workload, compatibility, _roll
from poe2_engine.practice_encounters import practice_encounters
from poe2_engine.sim import simulate_map_suite, simulate_map_run, _next_pack_fraction
from poe2_engine.pob_runtime import BuildStats


def stats():
    return BuildStats.from_dict(dict(life=4000, physMaxHit=6000, minEleMaxHit=15000,
                                     chaosMaxHit=6500, mana=600, speed=2, moveSpeedMod=1.1,
                                     effectiveDPS=250000, fireRes=75, coldRes=75, lightningRes=75))


def test_t15_uses_high_tags_and_mutually_exclusive_families():
    pool = POOLS["T15"]
    assert len(pool) == 32
    assert "MapMonsterCritIncrease3" in pool and "MapMonsterCritIncrease4" not in pool
    assert not any("AdditionalProjectiles" in k for k in pool)
    assert [slots(n) for n in range(7)] == [0, 1, 1, 2, 2, 2, 3]
    for preset in PRESETS:
        for seed in range(24):
            d = generate_map(preset, seed)
            assert len(d["tablets"]) <= slots(len(d["mods"]))
            assert d["revives"] == min(5, 6 - len(d["mods"]))
            groups = [("T15", d["mods"] + d["bonus"])] + [(t["kind"], t["mods"]) for t in d["tablets"]]
            for base, group in groups:
                seen = set()
                for row in group:
                    assert POOLS[base][row["id"]] > 0
                    side, families, bounds = AFFIXES[row["id"]]
                    assert side == row["side"] and seen.isdisjoint(families)
                    seen.update(families)
                    assert all(lo <= row["stats"][k] <= hi for k, (lo, hi) in bounds.items())
            assert all(sum(m["side"] == side for m in d["mods"]) <= 3 for side in [1, 2])
    import random
    with pytest.raises(ValueError):
        _roll(random.Random(1), "T15", (0, 2), forced=("MapSpreadChilledGround3", "MapSpreadShockedGround3"))


def test_city_rare_tablets_and_no_unearned_slot():
    tablets = ("Breach",) * 4
    with pytest.raises(ValueError):
        generate_map("heavy", 9, False, tablets)
    plan = generate_map("heavy", 9, True, tablets)
    assert len(plan["atlas"]) == 3 and plan["tabletScale"] == .75
    assert len(plan["tablets"]) == 4 and all(len(t["mods"]) == 4 for t in plan["tablets"])
    assert len(plan["packs"]) >= 70
    assert generate_map("stress", 0)["effects"]["shock"]
    assert generate_map("stress", 1)["effects"]["recovery"] == .6
    assert generate_map("stress", 3)["effects"]["penetration"] == 14


def test_city_tablet_reduced_effect_rounds_up_poe2_101():
    """PoE2 1.0.1: 'x% reduced Effect of Tablet Explicit Modifiers stats now round up.'"""
    from poe2_engine.map_device import _resolve, _scale_tablet_value

    assert _scale_tablet_value(1, 0.75) == 1
    assert _scale_tablet_value(5, 0.75) == 4
    assert _scale_tablet_value(4, 0.75) == 3
    assert _scale_tablet_value(15, 0.75) == 12
    assert _scale_tablet_value(-25, 0.75) == -19
    assert _scale_tablet_value(0, 0.75) == 0

    tabs = [{
        "kind": "Breach",
        "mods": [
            {"id": "TowerPackSizeIncrease1", "side": 1, "stats": {"map_pack_size_+%": 5}},
            {"id": "TowerAdditionalStrongbox1", "side": 2, "stats": {"map_num_extra_strongboxes": 1}},
            {"id": "TowerMapAdditionalUniqueMonsterModifier", "side": 2, "stats": {"map_unique_monster_num_additional_modifiers": 1}},
        ],
    }]
    eff = _resolve([], tabs, 0.75)
    assert eff["pack"] == pytest.approx(1.04), "5 * 0.75 = 3.75 rounds up to 4%"
    assert eff["events"] == {"TowerAdditionalStrongbox1": 1}, "+1 explicit rounds up to 1, not truncated to 0"
    assert eff["bossMods"] == 1, "+1 unique boss mod preserved under 25% reduced effect"

    # City maps with TowerMapAdditionalModifier now preserve +1 bonus T15 modifier (1 * 0.75 -> ceil -> 1).
    city_with_extra = None
    for seed in range(60):
        candidate = generate_map("heavy", seed, True)
        if any(m["id"] == "TowerMapAdditionalModifier" for t in candidate["tablets"] for m in t["mods"]):
            city_with_extra = candidate
            break
    assert city_with_extra is not None
    assert len(city_with_extra["bonus"]) >= 1


def test_live_suite_matches_lab_and_screen_is_nested():
    book = json.loads(json.dumps(practice_encounters()))
    assert len(book["maps"]) == 28
    short = simulate_map_suite(stats(), runs=6, seed=2)
    final = simulate_map_suite(stats(), runs=24, seed=2)
    assert (short.runs, final.runs) == (6, 24)
    for name, row in short.per_scenario.items():
        assert row["outcome"] == final.per_scenario[name]["outcome"]
        lab = book["maps"][name]
        assert row["mods"] == lab["labels"]
        assert lab["packs"] == workload(lab["seed"])["packs"][lab["first"]:lab["first"]+3]
        assert row["packs"] == lab["totalPacks"]
        assert row["rares"] == lab["rares"]
    assert short.maps_per_hour == pytest.approx(short.completed_maps_per_elapsed_hour, abs=.06)
    assert compatibility(final.per_scenario)
    assert not compatibility({"one": {"outcome": "died", "affixes": ["MapMonsterLifeIncrease3"]}})
    with pytest.raises(ValueError):
        simulate_map_run(stats(), map_plan=workload(0), stats_already_adjusted_for_mods=True)


def test_coverage_requires_reach_and_delivery():
    g = SimpleNamespace(granted_effect_id="fixture", archetype="straight_projectile",
                        range_m=15, pierce=0, chain=0, projectiles=4)
    assert not _next_pack_fraction(g, 6, 0)
    g.pierce = 1
    assert _next_pack_fraction(g, 6, 0) == .5
    assert not _next_pack_fraction(g, 6, 6)
    assert not _next_pack_fraction(g, 24, 0)
    g.pierce, g.chain = 0, 1
    assert _next_pack_fraction(g, 4, 0) == .5
    assert not _next_pack_fraction(g, 12, 0)


@pytest.mark.parametrize("mode", ["softcore", "hardcore"])
def test_suite_reuse_matches_independent_map_setup(monkeypatch, mode):
    from dataclasses import asdict
    from poe2_engine import sim

    first, second = stats(), stats()
    second.effective_dps *= .8
    second.physical_dps = second.effective_dps
    first.fire_dps = first.effective_dps
    options = [sim.PackClearOption("main", None, first),
               sim.PackClearOption("partner", None, second)]

    def run():
        return asdict(sim.simulate_map_suite(first, runs=24, seed=1701, playstyle=mode,
                                              pack_clear_options=options))

    original = sim.simulate_map_run

    def independent(*args, **kwargs):
        kwargs.pop("_setup")
        return original(*args, **kwargs)

    cached = run()
    # Mutating an option between suites must invalidate every prepared value.
    first.effective_dps *= .1
    changed = run()
    assert changed != cached
    monkeypatch.setattr(sim, "simulate_map_run", independent)
    assert run() == changed
    first.effective_dps = stats().effective_dps
    assert run() == cached


def test_six_mod_death_ends_softcore_map_and_hc_has_no_retries():
    lethal = replace(stats(), life=1, phys_max_hit=1, min_ele_max_hit=1, chaos_max_hit=1)
    for mode in ["softcore", "hardcore"]:
        r = simulate_map_run(lethal, runs=3, seed=3, map_plan=generate_map("stress"), playstyle=mode)
        assert not r.completion_rate and not r.deathless_rate
