from contextlib import closing
from xml.etree import ElementTree as ET

import networkx as nx
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.rotation_import import _reservation_options, _seed


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_snapshot_keeps_quest_flags_and_paid_set_and_drops_free_conditions(gd):
    doc = ET.fromstring("""
    <PathOfBuilding>
      <Build mainSocketGroup="3" level="92"/>
      <Tree><Spec classId="8" ascendClassId="3" nodes="1,2,3">
        <WeaponSet1 nodes="1"/><WeaponSet2 nodes="2"/>
        <Sockets><Socket itemId="2" nodeId="3"/></Sockets>
        <Overrides><AttributeOverride intNodes="3"/></Overrides>
      </Spec></Tree>
      <Items><Item id="2">Test Jewel</Item><ItemSet id="1" weaponSet="2"/></Items>
      <Config><ConfigSet id="1">
        <Input name="questSpirit" boolean="false"/><Input name="multiplierRage" number="30"/>
        <Input name="conditionEnemyArmourBroken" boolean="true"/>
      </ConfigSet></Config>
      <Skills><SkillSet id="1">
        <Skill source="Default Attack"><Gem nameSpec="Raise Shield"/></Skill>
        <Skill><Gem nameSpec="Eternal Rage"/></Skill>
        <Skill set2="false"><Gem nameSpec="Shield Wall"/></Skill>
        <Skill><Gem nameSpec="Sunder"/></Skill>
        <Skill><Gem nameSpec="Berserk"/></Skill>
      </SkillSet></Skills>
    </PathOfBuilding>""")
    spec = _seed(gd, doc)
    assert spec["activeWeaponSet"] == 1
    assert spec["weaponSets"] == {"1": 1, "2": 2}
    assert spec["attributeChoices"] == {"3": 3}
    assert spec["items"] == [dict(slot="Jewel 3", raw="Test Jewel")]
    assert spec["config"] == dict(questSpirit=False, multiplierRage=0, enemyDistance=10,
                                  enemyLevel=82, enemyIsBoss="Pinnacle", conditionShieldWallSlammed=True)
    assert spec["skills"][0]["gems"][0]["name"] == "Shield Wall"
    assert [names for names, _ in _reservation_options(gd, spec)] == [
        ["Eternal Rage"], ["Berserk"], ["Eternal Rage", "Berserk"]]
    # Replacing player Slam with a totem Slam (Shockwave Totem) must NOT earn conditionShieldWallSlammed!
    doc.find("Skills/SkillSet/Skill[4]/Gem").set("nameSpec", "Shockwave Totem")
    assert "conditionShieldWallSlammed" not in _seed(gd, doc)["config"]
    doc.find("Skills/SkillSet/Skill[4]/Gem").set("nameSpec", "Sunder")
    doc.find("Skills/SkillSet/Skill[4]").set("enabled", "false")
    assert "conditionShieldWallSlammed" not in _seed(gd, doc)["config"]


def test_imported_staged_skill_is_priced_at_the_same_stages_as_training(gd):
    def main_gem(attrs):
        return _seed(gd, ET.fromstring(f"""
        <PathOfBuilding>
          <Build mainSocketGroup="1" level="92"/>
          <Tree><Spec classId="8" ascendClassId="3" nodes="1"/></Tree>
          <Items><ItemSet id="1"/></Items><Config><ConfigSet id="1"/></Config>
          <Skills><SkillSet id="1"><Skill><Gem {attrs}/></Skill></SkillSet></Skills>
        </PathOfBuilding>"""))["skills"][0]["gems"][0]

    # A planner that leaves the field empty means one stage to Preview.
    assert main_gem('nameSpec="Flameblast"')["skillStageCount"] == gd.find_gem("Flameblast").max_stages == 10
    assert main_gem('nameSpec="Flameblast" skillStageCount="nil"')["skillStageCount"] == 10
    assert main_gem('nameSpec="Flameblast" skillStageCount="4"')["skillStageCount"] == 4
    assert "skillStageCount" not in main_gem('nameSpec="Shield Wall"')


def test_native_chained_types_in_either_order_and_alternate_class_start(gd):
    cls = next(c for c in gd.classes.values() if c.name == "Huntress")
    warrior = next(c for c in gd.classes.values() if c.name == "Warrior")
    paths = nx.single_source_shortest_path(gd.main_graph, cls.start_node_id)
    node = next(n for n in paths if gd.nodes[n].get("isJewelSocket"))
    remote = next(n for n in gd.main_graph[warrior.start_node_id] if n not in paths[node])
    jewel = "Rarity: UNIQUE\nSplit Personality\nRuby\nImplicits: 0\nCan Allocate Passive Skills from the Warrior's starting point"
    spec = dict(classId=cls.id, ascendancyId=0, level=95, nodes=paths[node][1:] + [remote],
                includeExports=True, items=[dict(slot=f"Jewel {node}", raw=jewel),
                    dict(slot="Weapon 1", raw="Rarity: NORMAL\nWarpick"),
                    dict(slot="Weapon 2", raw="Rarity: NORMAL\nEffigial Tower Shield")])

    def probe(*support_names):
        gems = [dict(name="Shield Wall", level=7, quality=0),
                *[dict(name=n, level=1, quality=0) for n in support_names]]
        ev = worker.evaluate_spec(dict(spec, skills=[dict(gems=gems)]))
        assert ev.ok, ev.error
        root = ET.fromstring(ev.pob_xml)
        assert str(remote) in root.find("Tree/Spec").get("nodes").split(",")
        return [g.get("nameSpec") for g in root.findall("Skills/SkillSet/Skill[1]/Gem")][1:]

    links = ["Ahn's Citadel", "Kaom's Madness"]
    with closing(PoBWorker()) as worker:
        assert probe(*links) == links
        assert probe(*reversed(links)) == links[::-1]
        assert probe(links[-1]) == []
