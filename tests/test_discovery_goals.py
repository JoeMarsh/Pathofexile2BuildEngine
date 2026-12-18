from copy import deepcopy
from types import SimpleNamespace as NS
from xml.etree import ElementTree as ET

import networkx as nx
import pytest

from poe2_engine import dependency_search as search
from poe2_engine.data_extractor import allocated_stats, load_game_data
from poe2_engine.discovery_goals import main_links, primary, propose, _target_present
from poe2_engine.rotation_import import _seed
from poe2_engine.verifier import VerificationReport


def test_unequal_intact_weapon_sets_do_not_grant_free_shared_passives():
    from poe2_engine.tree_optimizer import sanitize_ci_es_bypass_nodes
    graph = nx.Graph([(0,1),(1,2),(2,3),(3,4),(4,5),(1,6),(6,7),(7,8)])
    gd = NS(main_graph_for=lambda *_:graph,
            nodes={n:dict(name="Damage",stats=["4% increased Damage"]) for n in graph})
    main, first, second = [1,2,3,4,5],[2,3,4,5],[6,7,8]
    assert sanitize_ci_es_bypass_nodes(gd,0,"Test",[],main,first,second)==(main,first,second)
    gd.nodes[4].update(isNotable=True, stats=["10% increased Damage", "+10 to Dexterity"])
    assert sanitize_ci_es_bypass_nodes(gd,0,"Test",[],main,first,second)==(main,first,second)
    for protected in (["+10 to Dexterity"], ["5% increased maximum Life", "+10 to Dexterity"]):
        gd.nodes[4]["stats"] = protected
        assert 4 not in sanitize_ci_es_bypass_nodes(gd,0,"Test",[],main,first,second)[1]
    gd.nodes[4].update(isNotable=False, stats=["4% increased Damage"])
    gd.nodes[2]["isKeystone"]=True
    assert 2 not in sanitize_ci_es_bypass_nodes(gd,0,"Test",[],main,first,second)[1]


def test_only_the_selected_option_earns_a_grant():
    parent = dict(stats=["Grants Skill: X", "Grants Skill: Y"], variantOptions=[
        dict(effectId=6,stats=["Grants Skill: X"]),dict(effectId=7,stats=["Grants Skill: Y"])])
    assert allocated_stats(parent, 2, {"2":7}) == ["Grants Skill: Y"]
    assert allocated_stats(parent, "2", {2:6}) == ["Grants Skill: X"]
    assert not allocated_stats(parent, 2, {})
    assert not allocated_stats(parent, 2, {2:99})
    assert allocated_stats(dict(stats=["Always"]), 2, {}) == ["Always"]


def test_disjoint_edits_preserve_an_optional_refund_and_index():
    original = dict(nodes=[1,2,3], attributeChoices={"1":4,"2":7}, skills=["buff","main"], mainSocketGroup=2)
    first = dict(original,skills=["main"],mainSocketGroup=1,attributeChoices={"1":8,"2":7})
    second = dict(original,nodes=[1,3,5],attributeChoices={"1":4,"5":6})
    assert search._combine_changes(original,first,second)==dict(nodes=[1,3,5],attributeChoices={"1":8,"5":6},
                                                                skills=["main"], mainSocketGroup=1)
    assert search._combine_changes(original, first, first) is None
    assert original["attributeChoices"] == {"1":4,"2":7}


def test_costly_option_is_retained_without_relaxing_floor(monkeypatch):
    gd=NS(nodes={1:dict(name="Parent",isMultipleChoice=True),
                 2:dict(name="Current",isMultipleChoiceOption=True),
                 3:dict(name="Other",isMultipleChoiceOption=True)},
          ascendancy_graphs={"Class":nx.Graph([(1,2),(1,3)])})
    def report(damage,ehp):
        return VerificationReport(valid=True,xml_roundtrip_checked=True,xml_roundtrip_ok=True,
                                  witnessed_effective_dps=damage,total_ehp=ehp)
    monkeypatch.setattr(search,"verify_build_spec",lambda *a,**k:report(130,85))
    log={}
    spec=dict(nodes=[1,2],skills=[])
    assert search.optimise_choices(None,gd,spec,None,None,"Class",report(100,100),set(),log,keep_frontier=True) is None
    assert log["attempts"][0]["status"]=="lower_ehp"
    assert log["tradeoffs"][0]["spec"]["nodes"]==[1,3]
    assert spec["nodes"]==[1,2]


def test_only_primary_nodes_and_main_group_count():
    spec=dict(nodes={"1","2","3","4"},sets={1:{"1"},2:{"3"},3:{"4"}},
              groups=[(["Attack","One"],[1]),(["Attack","Two","Three"],[3])])
    assert primary(spec)=={"1","2"}
    assert main_links(spec,"Attack")==["One"]


def test_links_require_the_actual_source_and_correct_set():
    goal=dict(kind="utility_links",name="Action",links=["Buff"],
              provider=dict(slot="Weapon 1",gem_id="id",sets=[1]))
    inspection=dict(socketGroups=[dict(gems=[dict(name="Action"),dict(name="Buff")])])
    root=ET.fromstring('<Build><Skills><SkillSet id="1"><Skill slot="Weapon 1" set2="false" set3="false">'
                       '<Gem nameSpec="Action" gemId="id"/><Gem nameSpec="Buff"/></Skill></SkillSet></Skills>'
                       '<Tree><Spec/></Tree></Build>')
    def check():
        return _target_present(dict(inspection=inspection,xml=ET.tostring(root)),goal,{}, {})
    assert check()=="native_source_or_links_not_retained"
    group=root.find("Skills/SkillSet/Skill")
    group.set("source","Default Attack")
    assert not check()
    group.set("set3","true")
    assert check()=="native_source_or_links_not_retained"


def test_target_does_not_remove_the_main_or_recovery_group():
    def gem(name):
        return NS(id=name,name=name,is_support=False,from_item=False,spirit_cost=0,is_spirit=False)
    gd=NS(gems_by_name={"New":gem("New")},nodes={})
    data=dict(entry=dict(main_skill="Main",budget_tier="endgame",ascendancy_name="Class",
                         charge_setup=dict(skill="Source")),
              verification=dict(charge_payment=dict(recovery_skill="Pay")),
              audit_spec=dict(skills=[dict(gems=[dict(name=n)]) for n in ["Main","Source","Pay"]]))
    goal=dict(kind="skill", name="New")
    assert propose(gd,data,goal,{})==(None,"no_replaceable_group")
    data["audit_spec"]["skills"].append(dict(gems=[dict(name="Optional")]))
    before=deepcopy(data)
    trace={}
    result,err=propose(gd,data,goal,trace)
    assert not err and trace["replaced"]=="Optional"
    assert result["skills"][-1]["gems"][0]["name"]=="New"
    assert data==before


def test_third_set_and_default_attack_are_preserved():
    gd=load_game_data(auto_extract=False)
    gem=gd.find_gem("Earthquake")
    assert gd.gems_by_id[gem.id].name==gem.name
    doc=ET.fromstring("""<PathOfBuilding>
      <Build mainSocketGroup="1" level="90"/>
      <Tree><Spec classId="8" ascendClassId="3" nodes="1,2,3">
        <WeaponSet3 nodes="3"/>
        <Overrides><VariantOverride nodeId="1" effectId="99"/></Overrides>
      </Spec></Tree>
      <Items><ItemSet id="1" weaponSet="3"/></Items>
      <Config><ConfigSet id="1"/></Config>
      <Skills><SkillSet id="1">
        <Skill set1="false" set2="false"><Gem nameSpec="Earthquake"/></Skill>
        <Skill source="Default Attack" slot="Weapon 1 Set 3" set1="false" set2="false">
          <Gem nameSpec="Sword Slash"/><Gem nameSpec="Rapid Attacks II"/>
        </Skill>
      </SkillSet></Skills></PathOfBuilding>""")
    spec=_seed(gd,doc)
    assert spec["activeWeaponSet"]==3 and spec["weaponSets"]=={"3":3}
    assert spec["attributeChoices"]=={"1":99}
    assert spec["skills"][1]["grantDefault"] and spec["skills"][1]["slot"]=="Weapon 1 Set 3"
    del doc.find("Skills/SkillSet/Skill[2]").attrib["slot"]
    with pytest.raises(ValueError,match="weapon slot"):
        _seed(gd,doc)
