from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from poe2_engine import support_recovery as sr


@pytest.fixture
def setup(monkeypatch):
    def support(name, description="", lineage=False):
        return NS(name=name, description=description, id=name, is_lineage=lineage)

    candidates = [support("raw"), support("timed", "provides a Vampiric Boost every few seconds"),
                  support("unfunded", lineage=True), support("already installed", lineage=True)]
    gd = NS(get_compatible_supports=lambda *a, **kw: candidates, find_gem=support)
    spec = {"skills": [{"gems": [{"name": "main"}]}, {"gems": [{"name": "already installed"}]}],
            "config": {"conditionEnemyFrozen": True, "enemyLevel": 82}}
    tier = NS(name="endgame", support_slots=1, character_level=95, is_ssf=False)
    monkeypatch.setattr(sr, "needs_frenzy", lambda *_: True)
    monkeypatch.setattr(sr, "support_family_keys", lambda gem: {gem.name})

    def score(ids, socket_group_index):
        assert "unfunded" not in ids and "already installed" not in ids
        return {"scores": {"raw": {"name": "raw", "dps": 100}, "timed": {"name": "timed", "dps": 0}}}

    def verify(worker, gd, trial, *args, **kwargs):
        assert trial["config"] == {"enemyLevel": 82}
        name = trial["skills"][0]["gems"][-1]["name"]
        return NS(valid=True, xml_roundtrip_checked=True, xml_roundtrip_ok=True,
                  dropped_slots=[], dropped_nodes=[], warnings=[], hard_violations=[],
                  witnessed_config={"enemyLevel": 82, "overrideFrenzyCharges": 3},
                  charge_payment={"period": 2}, total_ehp=500,
                  witnessed_effective_dps={"raw": 110, "timed": 120, "main": 100}[name])

    monkeypatch.setattr(sr, "verify_build_spec", verify)
    worker = NS(score_supports=score, evaluate_spec=lambda spec: NS(ok=True))
    return worker, gd, spec, support("main"), tier, NS(price_of_lineage_support=lambda name: 1), 0, []


def test_periodic_challenger_beats_higher_raw_damage(setup):
    original = deepcopy(setup[2])
    final, report, spent = sr.recover_links(*setup, shortlist=1)
    assert setup[2] == original
    assert report.witnessed_effective_dps == 120 and spent == 0
    assert final["skills"][0]["gems"][1]["name"] == "timed"
    assert "conditionEnemyFrozen" not in final["config"]


@pytest.mark.parametrize("field,value", [
    ("total_ehp", 499), ("charge_payment", {}), ("xml_roundtrip_ok", False),
    ("dropped_nodes", [4]), ("warnings", ["xml_roundtrip_dps_drift:8%"]),
])
def test_decline_unconfirmed_upgrade(setup, monkeypatch, field, value):
    native = sr.verify_build_spec

    def verify(worker, gd, spec, *args, **kwargs):
        result = native(worker, gd, spec, *args, **kwargs)
        if len(spec["skills"][0]["gems"]) > 1:
            setattr(result, field, value)
        return result

    monkeypatch.setattr(sr, "verify_build_spec", verify)
    final, report, _ = sr.recover_links(*setup)
    assert report.witnessed_effective_dps == 100
    assert final["skills"][0]["gems"] == [{"name": "main"}]


def test_paid_challenger_respects_locks_and_cap(setup, monkeypatch):
    worker, gd, spec, gem, tier, economy, _, log = setup
    spec["skills"][0]["gems"].append({"name": "old"})
    original = deepcopy(spec)
    monkeypatch.setattr(gd, "find_gem", lambda n: NS(name=n, is_support=True, is_lineage=False))
    calls = []

    def verify(worker, gd, trial, gem, **kwargs):
        name = trial["skills"][0]["gems"][1]["name"]
        calls.append(name)
        return NS(valid=True, xml_roundtrip_checked=True, xml_roundtrip_ok=True, dropped_nodes=[],
                  dropped_slots=[], warnings=[], hard_violations=[], witnessed_config={"enemyLevel": 82},
                  charge_payment={"period": 2}, total_ehp=500, witnessed_effective_dps=100 if name == "old" else 120)

    monkeypatch.setattr(sr, "verify_build_spec", verify)
    assert sr.improve_links(*setup, locked=["old"]) is None
    assert calls == ["old"]
    calls.clear()
    updated, report, net = sr.improve_links(*setup, limit=1)
    assert calls == ["old", "raw"]
    assert log[-1]["reason"] == "selected" and report.witnessed_effective_dps == 120 and net == 0
    assert updated["skills"][0]["gems"][1]["name"] == "raw"
    assert spec == original


def test_rescreen_diversifies_candidates_and_keeps_each_slot_rank(setup, monkeypatch):
    worker, gd, spec, gem, tier, economy, _, log = setup
    spec["skills"][0]["gems"].extend([{"name":"one"},{"name":"two"}])
    monkeypatch.setattr(gd,"find_gem",lambda n:NS(name=n,id=n,is_support=True,is_lineage=False))
    def verify(worker,gd,trial,gem,**kwargs):
        names=[g["name"] for g in trial["skills"][0]["gems"]]
        return NS(valid=True,xml_roundtrip_checked=True,xml_roundtrip_ok=True,dropped_nodes=[],
                  dropped_slots=[],warnings=[],hard_violations=[],witnessed_config={},
                  charge_payment={"period":2},total_ehp=500,
                  witnessed_effective_dps=130 if names[-1]=="timed" else 125 if "timed" in names else 100)
    monkeypatch.setattr(sr,"verify_build_spec",verify)
    worker.score_supports=lambda ids,**kwargs:{"scores":{
        "raw":{"name":"raw","dps":140},"timed":{"name":"timed","dps":110}}}
    trace={}
    result=sr.improve_links(*setup,limit=2,rescreen=trace)
    assert [r["support"] for r in log]==["raw","timed","timed"]
    assert len(trace["ranks"])==4 and sum(r["selected"] for r in trace["ranks"])==2
    assert result[1].witnessed_effective_dps==130
    assert log[-1]["reason"]=="selected" and log[-1]["replacing"]=="two"
    assert log[1]["reason"]=="outscored"


@pytest.mark.parametrize("share,locked,expected", [(0.64, (), ["Hard", "Cheap"]), (0.64, ("Weak",), ["Cheap", "Weak"]), (0.97, (), None)])
def test_late_links_are_swapped_when_mana_cannot_pay_them(monkeypatch, share, locked, expected):
    """A late support check ranks full damage. A Tactician kept links with mana for 64% of the casts and lost 8 points."""
    cheap = NS(id="cheap", name="Efficiency II", unlock_level=1)
    gd = NS(support_gems_by_name={"Efficiency II": cheap}, can_support_gem=lambda *_: True)
    report = lambda dps, mana: NS(valid=True, witnessed_effective_dps=dps, freeze_duty_cycle=NS(mana_throttle_mult=mana))
    paid = {("Hard", "Efficiency II"): 120, ("Efficiency II", "Weak"): 110}
    monkeypatch.setattr(sr, "verify_build_spec", lambda worker, gd, spec, gem, **_: report(
        paid[tuple(g["name"] for g in spec["skills"][0]["gems"][1:])], 1.0))
    spec = {"skills": [{"gems": [{"name": "Main"}, {"name": "Hard"}, {"name": "Weak"}]}]}
    log = []
    found = sr.repair_mana(None, gd, spec, NS(name="Main"), NS(character_level=92), report(100, share), log, locked=locked)
    if expected is None:
        assert found is None and not log
        return
    assert [g["name"] for g in found[0]["skills"][0]["gems"][1:]] == [n.replace("Cheap", "Efficiency II") for n in expected]
    assert [g["name"] for g in spec["skills"][0]["gems"][1:]] == ["Hard", "Weak"], "the original stays as it is"
    assert sr.repair_mana(None, gd, spec, NS(name="Main"), NS(character_level=92), report(118, share), [], locked=locked) is None
