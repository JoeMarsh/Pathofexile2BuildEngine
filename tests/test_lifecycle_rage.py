"""Keep lifecycle DPS and exported socket snapshots consistent on repaired gear."""

from types import SimpleNamespace

from poe2_engine.data_extractor import load_game_data
from poe2_engine.lifecycle_curve import _paid_loadout_dps, recheck_site_conditions
from poe2_engine.pob_runtime import BuildStats


def test_recheck_updates_stale_rage_and_prices_threshold_crossings():
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Earthquake")
    spec = {
        "config": {"enemyIsBoss": "Pinnacle", "multiplierRage": 30, "conditionLeeching": True},
        "skills": [{"gems": [{"name": gem.name}]}],
        "includeExports": True,
    }
    calls = []

    def probe(candidate):
        assert candidate["config"]["conditionLeeching"]
        rage = candidate["config"]["multiplierRage"]
        calls.append((rage, candidate["includeExports"]))
        stats = BuildStats.from_dict(dict(
            speed=1, hitChance=100, currentRage=rage, rageOnHit=5, rageCost=10,
            effectiveDPS=(100 + rage) * (2 if rage >= 10 else 1),
        ))
        return SimpleNamespace(stats=stats, ok=True, group_witnesses=[], active_weapon_set=1,
                               main_skill_name=gem.name)

    worker = SimpleNamespace(evaluate_spec=probe)
    ev = recheck_site_conditions(worker, gd, spec, probe(spec), gem, [], False)
    assert 0 < spec["config"]["multiplierRage"] < 10
    assert ev.stats.current_rage == spec["config"]["multiplierRage"]
    dps = _paid_loadout_dps(worker, gd, spec, ev, gem, [], False, {})
    assert ev.stats.effective_dps < dps < 220
    assert calls[-1] == (ev.stats.current_rage, True)


def test_weighted_socket_result_is_used_once():
    for measured in (0, 170):
        assert _paid_loadout_dps(None, None, {}, None, None, [], False, {"dps": measured}) == measured
