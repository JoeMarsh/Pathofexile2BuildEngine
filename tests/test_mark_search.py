import copy

import pytest

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.mark_search import (
    ICE, SNIPER, THUNDER, _legal, _mapping_trigger, _options, restore_sockets,
    saved_sockets, select_mark_herald, sniper_states,
)
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker
from poe2_engine.site_exporter import _load_archive_resilient, _reconstruct_spec_and_gear


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def group(*names):
    return {"gems": [{"name": n, "level": 1} for n in names]}


def attack():
    ev = EvaluationResult.from_raw({"ok": True})
    ev.stats = BuildStats.from_dict({
        "speed": 1, "hitChance": 100, "averageDamage": 100, "critChance": 25,
        "skillFlags": {"attack": True},
    })
    ev.group_witnesses = [
        GroupWitness(1, "Main", "Snipe", average_damage=100),
        GroupWitness(2, "Mark", SNIPER, is_mark=True, gems=[SNIPER, "Charged Mark"]),
        GroupWitness(3, "Herald", THUNDER, is_herald=True, shock_chance=100, average_damage=100),
    ]
    return ev


def test_crit_consumes_mark_before_ground_and_refresh_requires_another_crit():
    assert sniper_states(0, 1, False) == {(False, False): 1}
    for eternal in (True, False):
        states = sniper_states(100, 1, eternal)
        assert sum(states.values()) == pytest.approx(1)
        assert sum(v for (m, _), v in states.items() if m) == pytest.approx((1 + eternal) / 6)
        assert states[True, False] > 0
    states = sniper_states(26.12, 1.14381 * .91, True)
    assert .7 < sum(v for (_, s), v in states.items() if s) < .85
    assert sum(states.values()) == pytest.approx(1)
    assert not any(s and v for (_, s), v in sniper_states(100, .1, True).items())


def test_mapping_trigger_requires_an_independent_starter():
    ev = attack()
    assert not _mapping_trigger(ev, THUNDER, "", False)
    assert _mapping_trigger(ev, THUNDER, SNIPER, False)
    assert not _mapping_trigger(ev, THUNDER, SNIPER, True)
    assert not _mapping_trigger(ev, ICE, SNIPER, False)
    ev.group_witnesses[1].gems.pop()
    assert not _mapping_trigger(ev, THUNDER, SNIPER, False)
    ev.group_witnesses[0].shock_chance = 20
    assert _mapping_trigger(ev, THUNDER, "", True)
    ev.group_witnesses[0].freeze_buildup_avg = 100
    assert _mapping_trigger(ev, ICE, "", True)
    ev.stats.hit_chance = 0
    assert not _mapping_trigger(ev, ICE, "", True)


def test_options_preserve_links_and_honor_control_and_socket_limits(gd):
    ev = attack()
    spec = {"skills": [group("Snipe"), group("Freezing Mark", "Charged Mark"), group(ICE)]}
    def options(one_button=False):
        return list(_options(gd, gd.find_gem("Snipe"), spec, ev, one_button))
    before = copy.deepcopy(spec)
    trials = options()
    assert sum(t[3] for t in trials) == 1
    assert {(m, h) for m, h, *_ in trials} >= {(m, h) for m in (SNIPER, "", "Freezing Mark") for h in (ICE, THUNDER)}
    assert all(t[2][1]["gems"][1]["name"] == "Charged Mark" for t in trials if t[0])
    assert spec == before
    spec["skills"][1].update(label="Mark (Freezing Mark)", set1=False, set2=True)
    swapped = options()
    assert any(m == SNIPER and not s[1]["set1"] and s[1]["set2"] for m, _, s, _ in swapped)
    assert all(m for m, *_ in swapped)
    spec["skills"][1]["gems"][0]["enabled"] = False
    assert not any(m for m, *_ in options())
    spec["skills"].pop(1)
    assert {m for m, *_ in options(True)} == {""}
    spec["skills"].pop()
    assert not options(True)
    ev.stats.spirit_unreserved = 30
    assert any(h == THUNDER for _, h, *_ in options(True))
    spec["skills"].extend([group("Blink") for _ in range(7)])
    assert not any(m and h for m, h, *_ in options())
    spec["skills"].append(group("Called Shots", "Freezing Mark"))
    assert not options()
    spec["skills"][-1] = group("Freezing Mark", "Not a compatible support")
    assert not any(m for m, *_ in options())
    ev.stats.skill_flags["totem"] = True
    assert not options()


def test_illegal_candidates_are_rejected():
    ev = attack()
    assert _legal(ev, SNIPER, THUNDER)
    assert not _legal(ev, SNIPER, ICE)
    ev.stats.spirit_unreserved = -1
    assert not _legal(ev, SNIPER, THUNDER)
    ev.stats.spirit_unreserved = 1
    ev.stats.req_dex = ev.stats.dex_val + 1
    assert not _legal(ev, SNIPER, THUNDER)


def test_saved_sockets_round_trip_including_no_manual_mark():
    spec = {"skills": [group("Snipe"), group("Blink"), group(ICE), group("Freezing Mark")]}
    selected = saved_sockets([group("Snipe"), group(THUNDER), group(SNIPER, "Charged Mark")])
    restore_sockets(spec, selected, False)
    assert saved_sockets(spec["skills"]) == selected
    restore_sockets(spec, selected, True)
    assert spec["skills"] == [group("Snipe"), group("Blink"), group(THUNDER)]
    restore_sockets(spec, [], False)
    assert spec["skills"] == [group("Snipe"), group("Blink")]


def test_snipe_search_rebuilds_legal_weighted_winner(gd):
    path = CACHE_DIR / "map_elites_endgame.json"
    if not path.exists():
        pytest.skip("local endgame archive unavailable")
    entry = _load_archive_resilient(path).archetypes.get("Assassin::Snipe")
    if not entry:
        pytest.skip("no local Snipe build")
    spec, *_ = _reconstruct_spec_and_gear(
        gd, load_economy_snapshot(allow_network=False), entry, "endgame", False,
        eval_stats=None, include_exports=True,
    )
    spec["includeGroupWitness"] = True
    if not {"Freezing Mark", ICE} <= {g["gems"][0]["name"] for g in saved_sockets(spec["skills"])}:
        pytest.skip("archive no longer contains the original Mark and Herald pair")
    worker = PoBWorker()
    try:
        ev = worker.evaluate_spec(spec)
        checked, choice = select_mark_herald(worker, gd, spec, ev, gd.find_gem(entry.main_skill),
                                              [gd.find_gem(s) for s in entry.supports], False)
        assert checked.ok and checked.pob_xml
        assert choice["mark"] == SNIPER and choice["herald"] == THUNDER
        trials = {(t["mark"], t["herald"]): t for t in choice["trials"]}
        assert choice["dps"] > trials["Freezing Mark", ICE]["dps"]
        assert choice["dps"] == trials[SNIPER, ICE]["dps"] < checked.stats.effective_dps
        assert choice["mapping"] and not trials["Freezing Mark", THUNDER]["mapping"]
        assert 70 <= choice["groundPct"] < 100 and spec["config"]["conditionEnemyShocked"]
    finally:
        worker.close()
