from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS

import networkx as nx
import pytest


@pytest.fixture(autouse=True)
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/"scripts"))


def test_comparison_uses_both_inventories_and_keeps_unknown_prices():
    from discovery_benchmark import COMPONENTS, match, choose
    def prices(amount):
        return dict(subtotal=amount,base_only=1,unquoted_rares=3,unquoted_other=0)
    market={"player":prices(100),"1":prices(126),"2":prices(75),"3":prices(0)}
    row=dict(seed="1",reference="player",name="A")
    for group in COMPONENTS:
        for key in group:
            row[key]=row[key+"_candidate"]=row[key+"_reference"]=1
    outside=match(row,market,.25)
    inside=match(dict(row,seed="2",supports=0),market,.25)
    unknown=match(dict(row,seed="3"),market,.25)
    assert inside["score"]==.875 and outside["score"]==1
    assert inside["cost_band"]=="subtotal_only" and inside["engine_unknown"]==3
    assert unknown["gap"] is None
    assert choose([outside,inside,unknown])==[inside]
    assert choose([outside,unknown])==[outside]


def test_recurrence_counts_distinct_players_and_never_uses_outcomes():
    from discovery_benchmark import selected_plan
    data=dict(pairs=[],tasks={k:{} for k in ("a","b")})
    first=dict(category="supports",label="A",key="a")
    shared=dict(category="supports",label="B",key="b")
    for pid,seed,goals in (("x","1",[first,shared]),("x","2",[first]),("y","1",[shared])):
        data["pairs"].append(dict(seed=seed,player=pid,goals=goals))
    prior=deepcopy(data)
    picked=selected_plan(data,[dict(seed="1",player="x"),dict(seed="1",player="y")])
    assert len(picked["pairs"])==2 and set(picked["tasks"])=={"b"}
    assert prior==data


def test_component_and_radius_are_not_measured_rejections():
    from discovery_preferences import decision
    from discovery_benchmark import scope
    log=dict(nearby_notables=[dict(target=42,status="outside_local_radius")])
    trial=dict(discovery=dict(dependencies=log,selection=dict(uniques=dict(filters=[
        dict(name="Test",base="Boots",status="over_budget",cap=2,price=8)]))))
    target=dict(name="Other",node=42,kind="passive")
    assert scope(target,decision(trial,target))=="route_filter"
    assert scope(target,[dict(stage="nearby",result="screen_lower_ehp")])=="route_filter"
    assert scope(target,[dict(stage="nearby",result="outscored")])=="route_trial"
    assert scope(target,decision(trial,dict(target,node=44)))=="unobserved"
    item=dict(kind="item",name="Boots Test",gear={"Boots":"Rarity: UNIQUE\nTest\nBoots"})
    facts=decision(trial,item)
    assert facts[0]["result"]=="over_budget"
    assert scope(item,facts)=="component_or_inventory"
    assert decision(trial,dict(item,gear={"Boots":"Rarity: UNIQUE\nTest\nOther"}))==[]


def test_matching_seed_window_rejects_inheritance_and_missing_seeds():
    from discovery_campaign import validate_plan
    args=NS(ascendancy="A",skill="B",mode="softcore",seed=100,budget=50,count=1)
    task=dict(ascendancy_name="A",main_skill="B",playstyle="softcore",seed=100,
              max_divines_override=50,economy={},discovery_trace=True,dependency_search=True,
              tree_iterations=12,audit_map_runs=6,budget_name="endgame")
    plan=dict(selected=[100],tasks={"100":task})
    market=NS(to_dict=lambda:{})
    validate_plan(args,plan,market)
    with pytest.raises(ValueError):
        validate_plan(args,dict(plan,selected=[100,100]),market)
    task["parent"]={"name":"leak"}
    with pytest.raises(ValueError):
        validate_plan(args,plan,market)


def test_refund_value_avoids_expensive_leaf_and_preserves_input():
    from poe2_engine.tree_recovery import exchange_path
    graph=nx.Graph([(0,1),(1,2),(1,3),(1,4)])
    gd=NS(nodes={n:dict(name=str(n)) for n in graph},main_graph_for=lambda *a:graph,
          find_class=lambda _:NS(ascendancies=[],start_node_id=0))
    spec=dict(classId=1,nodes=[1,2,3],attributeChoices={},weaponSets={})
    assert exchange_path(gd,spec,4,max_passives=3)[2]==[2]
    assert exchange_path(gd,spec,4,max_passives=3,value=lambda n:100 if n==2 else 1)[2]==[3]
    assert spec["nodes"]==[1,2,3]
    gd.nodes[4]["unlockConstraint"]={"nodes":["3"]}
    assert exchange_path(gd,spec,4,max_passives=3,value=lambda n:100 if n==2 else 1)[2]==[2]


def test_distinct_counts_preserve_rolls_and_weapon_sets():
    from discovery_benchmark import build_identity
    a=dict(nodes=[2,1],weaponSets={"2":1},items=[dict(slot="B",raw="roll A"),dict(slot="A",raw="x")])
    b=dict(a,nodes=[1,2],items=list(reversed(a["items"])))
    assert build_identity(a)==build_identity(b)
    assert build_identity(a)!=build_identity(dict(b,weaponSets={"2":2}))
    b=deepcopy(b)
    b["items"][1]["raw"]="roll B"
    assert build_identity(a)!=build_identity(b)


def test_longer_route_can_win_without_a_charge_mechanic(monkeypatch):
    from poe2_engine.tree_recovery import challenge_nearby_notables
    from poe2_engine import tree_optimizer as tree
    graph=nx.path_graph(9)
    nodes={n:dict(name=str(n),isNotable=n in (5,8)) for n in graph}
    gd=NS(nodes=nodes,main_graph_for=lambda *a:graph,constants={},bases_by_type={},
          find_class=lambda _:NS(ascendancies=[],start_node_id=0))
    spec=dict(classId=1,level=50,nodes=[1],attributeChoices={},weaponSets={},items=[],
              skills=[dict(gems=[dict(name="Example")])])
    layout=NS(weapon_type="Wand",defense_profile="life",offense_profile="hit",dual_wield=False,
              giants_blood_shield=False,stat_axis="")
    monkeypatch.setattr(tree,"_keywords_for_skill",lambda *a,**k:[])
    monkeypatch.setattr(tree,"_excluded_node_phrases",lambda *a,**k:())
    def evaluate(trial):
        return NS(ok=True,active_weapon_set=1,stats=NS(combined_dps=120,total_ehp=80,str_val=40,
                  dex_val=40,int_val=40,req_str=0,req_dex=0,req_int=0,disabled_item_slots=[],spirit_unreserved=0))
    def report(dps):
        return NS(valid=True,charge_payment=None,xml_roundtrip_ok=True,xml_roundtrip_checked=True,
                  dropped_nodes=[],dropped_slots=[],hard_violations=[],warnings=[],total_ehp=80,
                  witnessed_effective_dps=dps,witnessed_config={})
    monkeypatch.setattr("poe2_engine.verifier.verify_build_spec",lambda *a,**k:report(120))
    log=[]
    result=challenge_nearby_notables(NS(evaluate_spec=evaluate),gd,spec,None,None,report(100),log,layout=layout)
    assert result[0]["nodes"]==[1,2,3,4,5]
    assert [(r["target"],r["status"]) for r in log]==[(5,"selected"),(8,"outscored")]
    assert log[1]["search"] == "extended" and log[1]["paid_rank"] == 2
    assert not challenge_nearby_notables(NS(),gd,dict(spec,requireIndependentCharges=True),None,None,
                                         report(100),[],layout=layout)


def test_scorecard_preserves_unknowns_failures_and_original_attempt():
    from discovery_scorecard import summarize

    row = dict(skill="first", ascendancy="class", exposure="pilot", first_pass="unresolved",
               engine_fixes="", preview_fixes="", diagnostic_fixes="", passing_seeds="", record="report")
    assert summarize([row])["rate"] is None
    assert summarize([row])["families"][0]["fixes"]["engine"] is None
    success = dict(row, skill="second", exposure="unseen", first_pass="passed",
                   engine_fixes="0", preview_fixes="0", passing_seeds="2")
    failed = dict(row, exposure="unseen", skill="third", first_pass="technical")
    result = summarize([row, success, failed, dict(row, exposure="unseen", skill="fourth")])
    assert result["rate"] == 1/3 and result["repeatable"] == result["technical"] == 1
    with pytest.raises(ValueError):
        summarize([success, dict(success, skill="SECOND")])
    for change in ({"engine_fixes":"1"}, {"preview_fixes":""}, {"passing_seeds":"0"}):
        with pytest.raises(ValueError):
            summarize([dict(success, **change)])

def test_paid_support_decision_shows_competing_choice_in_same_pass():
    from discovery_preferences import decision
    first = dict(support="a", reason="outscored", dps=21, replacing="c")
    second = dict(support="b", reason="selected", dps=25, replacing="c")
    log = dict(paid_links=[first, second])
    evidence, = decision(dict(discovery=dict(dependencies=log)), dict(kind="support", name="a"))
    assert evidence["candidate_dps"] == 21
    assert evidence["winner"]["support"] == "b" and evidence["winner"]["dps"] == 25


def test_support_ablation_preserves_common_links_and_both_controls():
    from discovery_link_ablation import crosses
    original = list("abcde")
    target = list("fdghi")
    tests = list(crosses(original, target))
    assert tests[0][2] == original and tests[-1][2] == target
    assert len({frozenset(group) for _, _, group in tests}) == len(tests) == 70
    assert all("d" in group and len(group) == 5 for _, _, group in tests)
    with pytest.raises(ValueError):
        list(crosses(original, target[:-1]))

@pytest.mark.parametrize("winner", [True, False])
def test_failed_support_placement_retries_another_slot_under_existing_gates(monkeypatch, winner):
    from poe2_engine import support_recovery as recovery

    base = dict(skills=[dict(gems=[dict(name=n) for n in ("skill", "cheap", "other", "third")])])
    gd = NS(find_gem=lambda name: NS(name=name, id=name))
    log = [dict(support=n, reason="unverified") for n in ("A", "B", "C")]
    if winner:
        log.append(dict(support="D", reason="selected", dps=11))
    screen = dict(baseline=10, ranks=[
        dict(support=n, replacing=old, selected=old == "cheap", score=12, cost=3)
        for n in "ABCD" for old in ("cheap", "other", "third")])

    def verify(worker, gd, spec, *args, **kwargs):
        support = next(g["name"] for g in spec["skills"][0]["gems"] if g["name"] in "ABCD")
        return NS(valid=True, xml_roundtrip_checked=True, xml_roundtrip_ok=True,
                  dropped_slots=[], dropped_nodes=[], charge_payment={"uses": 1}, warnings=[],
                  witnessed_effective_dps={"A":12, "B":19, "C":30, "D":11}[support],
                  total_ehp=9 if support=="B" else 10, hard_violations=[], witnessed_config={})

    monkeypatch.setattr(recovery, "verify_build_spec", verify)
    spec, report, cost = recovery.challenge_slots(None, gd, base, None, None, log, screen, 10)
    assert [r["support"] for r in log if r.get("retry_failed_placement")] == ["A", "B"]
    assert [r["support"] for r in log if r["reason"] == "selected"] == ["A"]
    assert spec["skills"][0]["gems"][2]["name"] == "A" and cost == 3
    assert base["skills"][0]["gems"][2]["name"] == "other"
