from xml.etree import ElementTree as ET

import pytest

from poe2_engine.conditional_skill_states import (
    SkillProbe,
    sample_condition,
    sample_ice_bite,
    sample_unbound,
)


XML = """<PathOfBuilding>
<Build mainSocketGroup="1"/>
<Skills><SkillSet>
  <Skill><Gem nameSpec="Elemental Weakness" skillId="curse"/></Skill>
  <Skill><Gem nameSpec="Comet" skillId="comet"/></Skill>
  <Skill><Gem nameSpec="Living Bomb" skillId="bomb"/><Gem nameSpec="Ice Bite II"/></Skill>
</SkillSet></Skills>
<Config><ConfigSet>
  <Input name="conditionHaveEnergyShield" boolean="true"/>
  <Input name="conditionEnemyShocked" boolean="true"/>
</ConfigSet></Config>
</PathOfBuilding>"""


def evaluate(text):
    root = ET.fromstring(text)
    groups = root.findall(".//Skill")
    assert groups[0].get("enabled") == "false"
    group = groups[int(root.find("Build").get("mainSocketGroup")) - 1]
    gem = group[0]
    stat = gem.find("StatSetIndex").get("index")
    assert stat == gem.find("StatSetCalcsIndex").get("index")
    config = {item.get("name"): item for item in root.findall(".//Input")}
    assert "conditionHaveEnergyShield" in config
    assert "conditionEnemyShocked" not in config
    damage = 100
    if "conditionFrozenEnemyRecently" in config:
        damage += 20
        if groups[2][1].get("enabled") != "false":
            damage += 30
    if "Unbound" in config:
        damage *= 1.5
    if "enemyIsBoss" in config:
        assert config["enemyIsBoss"].get("string") == "None"
        for element in ("Cold", "Lightning", "Fire", "Chaos"):
            assert config[f"enemy{element}Resist"].get("number") == "0"
        damage *= 2
    return {"name": gem.get("nameSpec"), "stats": {"ColdHitAverage": damage, "SetIndex": int(stat)}}


def test_ice_bite_isolates_the_link_from_other_freeze_conditions():
    samples = sample_ice_bite(XML, evaluate, include_inactive=True)
    assert set(samples) == {"base", "infused", "pack", "packInfused", "bomb"}
    for row in samples.values():
        assert row.multipliers() == {"Cold": 1.25}
    assert samples["base"].inactive["ColdHitAverage"] == 100
    assert samples["base"].without_support["ColdHitAverage"] == 120
    assert samples["packInfused"].active == {"ColdHitAverage": 300, "SetIndex": 2}


def test_disabled_support_skips_evaluation():
    xml = XML.replace('nameSpec="Ice Bite II"', 'nameSpec="Ice Bite II" enabled="false"')
    assert not sample_ice_bite(xml, lambda _: pytest.fail("unexpected probe"))


def test_unbound_does_not_leak_between_target_or_stat_sets():
    probes = (SkillProbe("Comet", "pack", 2, True), SkillProbe("Comet", "boss"))
    rows = sample_unbound(XML, evaluate, include_inactive=True, probes=probes)
    assert rows["pack"].active == {"ColdHitAverage": 300, "SetIndex": 2}
    assert rows["boss"].active == {"ColdHitAverage": 150, "SetIndex": 1}
    assert rows["boss"].inactive["ColdHitAverage"] == 100
    assert rows["boss"].multipliers() == {"Cold": 1.5}


def test_callback_must_return_the_requested_skill():
    with pytest.raises(ValueError, match="Expected Comet"):
        sample_condition(XML, lambda _: {"name": "Wrong"}, [SkillProbe("Comet", "hit")], "Unbound")
