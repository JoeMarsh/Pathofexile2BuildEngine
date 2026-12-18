from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace as NS
import pytest

from poe2_engine import support_recovery as sr


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/"scripts"))


@pytest.mark.parametrize("bad",["missing","unpaid","defence","no_gain",None])
def test_setup_link_requires_a_real_cycle_with_the_link(monkeypatch,bad):
    gem=NS(name="Second",id="second",description="Causes spells to cast faster.",is_lineage=False)
    gd=NS(get_compatible_supports=lambda *a,**k:[gem],find_gem=lambda name:gem)
    def report(dps):
        return NS(valid=True,xml_roundtrip_checked=True,xml_roundtrip_ok=True,dropped_slots=[],
                  dropped_nodes=[],warnings=[],hard_violations=[],witnessed_config={},charge_payment=dict(index=2,period=2),
                  witnessed_effective_dps=dps,total_ehp=100)
    def verify(worker,gd,trial,main,**kwargs):
        assert trial["config"]=={"enemyLevel":80}
        groups=[] if bad=="missing" else trial["skills"]
        kwargs["inspection_evidence"].update(inspection=dict(socketGroups=groups))
        r=report(100 if bad=="no_gain" else 110)
        if bad=="unpaid":
            r.charge_payment=None
        if bad=="defence":
            r.total_ehp=90
        return r
    monkeypatch.setattr(sr,"verify_build_spec",verify)
    monkeypatch.setattr(sr,"support_family_keys",lambda g:{g.name})
    spec=dict(level=95,skills=[dict(gems=[dict(name=n)]) for n in ["Main","Source"]],
              config=dict(enemyLevel=80,conditionEnemyFrozen=True))
    saved=deepcopy(spec)
    log=[]
    result=sr.challenge_setup_links(None,gd,spec,None,NS(support_slots=1),report(100),"Source",log)
    assert bool(result)==(bad is None)
    assert (log[0]["status"]=="selected")==bool(result)
    assert spec==saved
    assert sr.challenge_setup_links(None,gd,spec,None,NS(support_slots=1),report(100),"Other",[]) is None


def test_unobserved_is_distinct_from_a_loss(scripts):
    from discovery_preferences import classify,decision
    goal=dict(kind="support",name="Test")
    assert decision({},goal)==[]
    assert classify(dict(status="verified",dps_delta=100,ehp_delta=-4))=="tradeoff"
    assert classify(dict(status="verified",dps_delta=0,ehp_delta=0))=="same_measured_values"
    assert classify(dict(status="verified",dps_delta=1,ehp_delta=1))=="review_alternative"
    assert classify(dict(status="blocked"))=="blocked"
    screen=dict(skill="S",selected=[],damage={"Test":{"error":"failed"}},exclusions={},baseline=0)
    trial=dict(entry=dict(main_skill="S"),discovery=dict(screens=[screen]))
    assert decision(trial,goal)[0]["result"]=="screen_error"


def test_gate_requires_matching_seeds_prices_arms_and_preserves_failure(tmp_path,monkeypatch,scripts):
    import discovery_gate as gate
    monkeypatch.setattr(gate,"environment",lambda:dict(sample=1))
    prices=tmp_path/"prices.json"
    prices.write_text("{}")
    monkeypatch.setattr(gate,"EconomySnapshot",NS(from_dict=lambda v:NS(to_dict=lambda:v)))
    (tmp_path/"environment.json").write_text(json.dumps(gate.state(prices)))
    for arm in ("blind","control"):
        folder=tmp_path/arm
        folder.mkdir()
        task=dict(seed=111,economy={},dependency_search=arm=="blind")
        (folder/"plans.json").write_text(json.dumps(dict(layouts={},selected=[111],tasks={"111":task})))
        (folder/"111.json").write_text("{}")
        (tmp_path/(arm+".csv")).write_text("seed,passed,reasons\n111,True,\n")
    gate.check(tmp_path,prices)
    (tmp_path/"blind.csv").write_text("seed,passed,reasons\n111,False,unpaid\n")
    with pytest.raises(ValueError,match="Unverified"):
        gate.check(tmp_path,prices)
    assert "unpaid" in (tmp_path/"coverage.json").read_text()
    prices.write_text('{"changed":true}')
    with pytest.raises(ValueError,match="prices changed"):
        gate.check(tmp_path,prices)
