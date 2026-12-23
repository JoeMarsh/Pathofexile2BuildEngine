from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.rotation_optimizer import _solo_pack_config
from poe2_engine.skill_geometry import resolve_skill_geometry
from poe2_engine.sim import _pack_intersection, _pack_option_coverage, _skill_coverage_factor, PackClearOption
from poe2_engine.trainer import _wall_wave_weights
from poe2_engine.pob_runtime import BuildStats
from spatial_pack_audit import contact, audit


@pytest.fixture
def pair():
    wave = resolve_skill_geometry("Sunder")
    wall = resolve_skill_geometry("Shield Wall")
    if not wave or not wall:
        pytest.skip("Requires local game index")
    return wall, wave


def test_shared_patterns_and_contact_bounds(pair):
    wall, wave = pair
    doc = wall.to_preview_dict(partner=wave, include_pattern=True)
    shape = doc["spatialPattern"]
    assert shape["maxHits"] == 1 and shape["nearM"] == 1.4
    assert shape["frontM"] == 4 and len(shape["segments"]) == 8
    assert sorted({s[2] for s in shape["segments"]}) == [0, .04, .08, .12]
    assert contact(wall, 6) > contact(wall, 2)
    assert doc["partner"]["spatialPattern"] == wave.to_preview_dict(include_pattern=True)["spatialPattern"]
    seq = doc["partner"]["spatialPattern"]
    assert seq["excludeSource"] and seq["sourcesPerWave"] == 7 and seq["shockwaveRadiusM"] == 1.2
    assert seq["waves"] == [[.9, .9], [2., 1.1], [3.3, 1.3], [4.8, 1.5], [6.5, 1.7]]
    assert doc["partner"]["rangeM"] == 8.2
    assert doc["partner"]["secondary"]["kind"] == "shockwave"
    assert contact(wave, 11.) > 0 and not contact(wave, 12.)
    assert contact(wave, 4.5) > contact(replace(wave, step_radius_m=0), 4.5)
    assert contact(wave, 4.5) != contact(replace(wave, cascade_steps=2), 4.5)
    assert contact(wave, 4.5) == contact(replace(wave, shockwave_cap=99), 4.5)
    assert _pack_intersection(((4., 1.),)*2, (), 0, 0, 0) == _pack_intersection(((4., 1.),), (), 0, 0, 0)


def test_combo_weights_only_paid_hits(pair):
    wall, wave = pair
    witnesses = [SimpleNamespace(index=i, gem_name=n, average_damage=d)
                 for i, n, d in [(1, "Shield Wall", 300), (2, "Sunder", 100)]]
    kw = _wall_wave_weights(witnesses, "Sunder", lambda w: wave)
    assert kw["partner_hit_share"] == .25
    assert not _wall_wave_weights(witnesses[:1], "Sunder", lambda w: wave)
    opt = PackClearOption("combo", None, BuildStats.from_dict({}), geometry=wall, **kw)
    expected = .75 * _skill_coverage_factor(None, geometry=wall) + .25 * _skill_coverage_factor(None, geometry=wave)
    assert _pack_option_coverage(opt) == pytest.approx(expected)


def test_sunder_takes_more_of_a_pack_with_area_and_when_its_shockwaves_kill(pair, monkeypatch):
    from poe2_engine import official_credit
    # Counted on packs of 8 in two clusters, 4.5 m away: 3.0, 4.1 and 4.7 for the wave alone at 60%, 100% and 220% area,
    # 3.7, 5.0 and 6.4 with shockwaves that kill.
    _, wave = pair
    def taken(area, dps):
        stats = BuildStats.from_dict(dict(effectiveDPS=dps, speed=1.))
        return _skill_coverage_factor(None, area, stats, wave)
    assert [taken(a, 0.) for a in (.6, 1., 2.2)] == pytest.approx([3.0, 4.1, 4.7], abs=.35)
    monkeypatch.setattr(official_credit, "allowed", lambda *a, **k: False)
    assert taken(1., 1e6) == taken(1., 0.), "no credit for shockwaves while the rule is not verified"
    monkeypatch.setattr(official_credit, "allowed", lambda rule, part, **k: rule == "sunder_cascade_contact")
    assert [taken(a, 1e6) for a in (.6, 1., 2.2)] == pytest.approx([3.7, 5.0, 6.4], abs=.45)


def test_pack_opener_does_not_inherit_boss_conditions():
    flags = dict(conditionShieldWallSlammed=True, conditionEnemyArmourBroken=True,
                 conditionEnemySunderedArmour=True, conditionEnemyHasOpenWeakness=True,
                 conditionOpenWeaknessEnemyPresence=True)
    for name in ("Shield Wall", "Sunder"):
        assert _solo_pack_config(flags, 95, name) == dict(enemyLevel=82, enemyIsBoss="None")
    assert all(flags.values())


def test_adjacent_pack_probe_never_bridges_a_rare(pair):
    _, wave = pair
    pack = dict(kind="pack", incoming_m=6, enemies=[dict(count=5)])
    route = dict(steps=[pack, pack, dict(kind="rare"), pack])
    result = audit([route], wave)
    assert result["pairs"] == 1
    assert result["aligned"]["mean_secondary_targets"] > result["offset"]["mean_secondary_targets"]
