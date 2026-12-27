"""Life, Mana and Energy Shield Leech runs for a second, also after its hit killed the target."""
from dataclasses import replace

import pytest

from poe2_engine import official_credit, sim
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, PoBWorker

LEECH = {"life": (600., 1.), "mana": (50., 1.)}


@pytest.fixture
def verified(monkeypatch):
    was = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *a, **k: rule == "leech_outlives_its_target" or was(rule, *a, **k))


def stats(**changes):
    return replace(BuildStats.from_dict({}), speed=4., average_damage=1e5, running_leech=LEECH, **changes)


def test_nothing_runs_on_while_the_rule_is_unverified():
    leech = sim._RunningLeech(stats())
    assert not leech.runs and leech.after("life", 5.) == 0
    assert leech.share(1e4) == 0.25, "overkill leech stays bounded by monster HP even when after_kill is unverified"


def test_the_last_leech_bridges_the_way_to_the_next_pack(verified):
    leech = sim._RunningLeech(stats())
    assert leech.after("life", 5.) == 600 * .75, "a hit every quarter of a second covers the first quarter already"
    assert leech.after("life", .5) == 600 * .5, "the next pack comes first"
    assert leech.after("mana", 5.) == 50 * .75 and leech.after("es", 5.) == 0
    assert leech.after("life", 5., .5, .5) == 600 * (.75 + .5 + .5), "Engage before the next use is a pause as well"
    assert sim._RunningLeech(stats(), use_s=2.).after("life", 5.) == 0, "slow uses are paid by the rate itself"
    assert not sim._RunningLeech(replace(stats(), running_leech={})).runs


def test_a_hit_leeches_from_no_more_life_than_the_monster_had(verified):
    assert sim._RunningLeech(stats()).share(1e4) == .25, "of the 40,000 damage that count at most"
    assert sim._RunningLeech(replace(stats(), average_damage=2e4)).share(1e4) == .5
    assert sim._RunningLeech(stats()).share(1e6) == 1


def test_a_map_pays_it_once_per_pack_and_rare_monster(verified, monkeypatch):
    paid = []
    real = sim._RunningLeech.after
    monkeypatch.setattr(sim._RunningLeech, "after", lambda self, key, *gaps: paid.append(key) or real(self, key, *gaps))
    build = stats(life=1e6, effective_dps=1e6, total_dps=1e6, phys_max_hit=1e6, min_ele_max_hit=1e6, fire_res=75, cold_res=75,
                  lightning_res=75, chaos_res=60, life_leech_rate=600.)
    gem = load_game_data(auto_extract=False).find_gem("Boneshatter")
    sim.simulate_map_run(build, main_gem=gem, profile="waystone_t15", runs=1, seed=3)
    profile = sim.MAP_PROFILES["waystone_t15"]
    assert paid.count("life") == profile.num_packs + profile.num_rares


def test_the_bridge_reports_the_part_that_runs_on():
    worker = PoBWorker()
    try:
        def leech(line):
            mace = "Rarity: RARE\nTest\nWooden Club\nImplicits: 0\n" + line
            return worker.evaluate_spec({
                "className": "Warrior", "ascendancyName": "None", "level": 90, "nodes": [], "config": {},
                "items": [{"slot": "Weapon 1", "raw": mace}],
                "skills": [{"gems": [{"name": "Boneshatter", "level": 20, "quality": 0}]}]}).stats
        some = leech("Leeches 8% of Physical Damage as Life")
        rate, seconds = some.running_leech["life"]
        assert seconds == 1 and rate == pytest.approx(some.life_leech_rate) and set(some.running_leech) == {"life"}
        assert leech("").running_leech == {}
    finally:
        worker.close()
