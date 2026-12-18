from poe2_engine.hc_requirements import assess, explain_hc
from poe2_engine.lifecycle_curve import is_hardcore_viable_stats


def healthy(**changes):
    return dict(dict(life=4000, es=0, fireRes=75, coldRes=75, lightningRes=75, chaosRes=60,
                     lifeRegen=0, chaosMaxHit=12000, physMaxHit=10000, eleMaxHit=30000,
                     dps=100000, ehp=30000, oneShotDeaths=0, mapSurvivalPct=100,
                     bossKillPct=100, hcStressPassed=True, allHcScenariosPassed=True), **changes)


def test_alternate_defence_path_and_certification():
    assert assess(healthy()) == (True, [], [])
    assert not assess(healthy(physMaxHit=9999))[0]
    assert assess(healthy(physMaxHit=6250, eleMaxHit=17500, ehp=40000))[0]
    assert not assess(healthy(hcStressPassed=False, hcCertified=True))[0]
    assert not is_hardcore_viable_stats(healthy(hcCertified=True, mapSurvivalPct=99.9))
    assert assess(healthy(hcCertified=True, ehp=10))[0]


def test_missing_does_not_invent_deaths_or_erase_independent_failures():
    ok, failed, missing = assess(healthy(bossKillPct=None, oneShotDeaths=None,
                                        mapSurvivalPct=99.9, fireRes=55, lifeRegen=-3))
    assert not ok
    assert len(missing) == 2 and len(failed) == 3
    assert "99.9%" in failed[0] and "100%" in failed[0]
    assert not any("Boss kills" in text for text in failed)
    assert not assess({}, stage="mid_game")[0]


def test_budget_uses_selected_variant_without_softcore_fallback():
    passing = healthy(viable=True)
    metadata = {"checkpoints": {"starter": passing, "mid_game": passing}}
    export = {"variants": {"hardcore": healthy(), "softcore": healthy(life=0)},
              "routes": {"hardcore": {"checkpoints": {"starter": dict(passing, dps=24000)}}}}
    report = explain_hc(metadata, export)
    assert "shared" not in report and "endgame" not in report
    assert report["mid_game"] == {"missing": ["No recorded results"]}
    assert "25,000" in report["starter"]["failed"][0]
    del export["routes"]
    assert explain_hc(metadata, export) == {"shared": True}
    assert not explain_hc(metadata, {"variants": {"balanced": healthy()}})


def test_immunity_and_mandatory_endgame_checks():
    ci = healthy(chaosMaxHit=1e9, life=1, es=4200, chaosRes=-60)
    assert assess(ci)[0]
    assert not assess(dict(ci, es=4199))[0]
    assert not assess(healthy(chaosRes=59))[0]
    assert not assess(healthy(life=3499))[0]
    assert not assess(healthy(viable=False), stage="starter")[0]
