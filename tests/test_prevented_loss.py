"""Life loss that a passive prevents is part of the largest hit a build survives, and is lost over the next seconds."""

import pytest

from poe2_engine.config import HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.optimizer import _build_spec_dict
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.sim import simulate_map_run

STATS = dict(effectiveDPS=160_000.0, combinedDPS=160_000.0, totalDPS=160_000.0, life=2400.0, totalEHP=14_000.0, mana=600.0,
             physMaxHit=5200.0, minEleMaxHit=9000.0, chaosMaxHit=7000.0, moveSpeedMod=1.2, speed=2.0, lifeRegen=60.0)


def survived(**change):
    return simulate_map_run(BuildStats.from_dict({**STATS, **change}), profile="waystone_t15_juiced", runs=300, seed=9).survival_rate


def test_maps_charge_what_was_prevented():
    free = survived()
    assert 0.5 < free < 0.95, "the case has to leave room in both directions"
    small, large = (survived(staggerDelayPct=p, staggerDelaySeconds=4.0, staggerIsDot=True) for p in (15.0, 40.0))
    assert large < small < free
    assert survived(staggerDelayPct=40.0, staggerDelaySeconds=4.0) < free, "a delayed hit costs as well"


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.mark.parametrize("cls, asc, node, option, low, high", [
    ("Duelist", "Master at Arms", 57008, 60964, 1.0, 50.0),  # Restraint, 0.5% for each Rage
    ("Duelist", "Master at Arms", 57008, 14514, 0.0, 0.0),  # Abundance prevents nothing
    ("Witch", "Blood Mage", 56162, None, 25.0, 25.0),  # Grasping Wounds
])
def test_the_calculator_reports_the_prevented_share(gd, cls, asc, node, option, low, high):
    import networkx as nx

    graph = gd.ascendancy_graphs[asc]
    start = next(n for n in graph if gd.nodes[n].get("isAscendancyStart"))
    gem = gd.find_gem("Eviscerate" if cls == "Duelist" else "Bone Cage")
    c = gd.find_class(cls)
    spec = _build_spec_dict(
        c, gd.find_ascendancy(c, asc), 95, gem, [gd.support_gems_by_name["Rage III"]] if cls == "Duelist" else [], [],
        synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, ascendancy_name=asc),
        [n for n in nx.shortest_path(graph, start, node) if n != start], {}, 20, 20,
        {**HONEST_BOSS_CONFIG, "multiplierRage": 20}, game_data=gd)
    if option:
        spec["attributeChoices"] = {**spec.get("attributeChoices", {}), str(node): option}
    worker = PoBWorker()
    try:
        stats = worker.evaluate_spec(spec).stats
    finally:
        worker.close()
    assert low <= stats.stagger_delay_pct <= high, (stats.stagger_delay_pct, stats.current_rage)
    assert stats.stagger_is_dot is (high > 0) and stats.stagger_delay_seconds == (4.0 if high else 0.0)
