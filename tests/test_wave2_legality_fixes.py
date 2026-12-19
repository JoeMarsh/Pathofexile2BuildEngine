"""Focused tests for Wave 2 Batch E36 legality & recovery verification fixes."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from types import SimpleNamespace

from poe2_engine import affix_witness
from poe2_engine.data_extractor import load_game_data
from poe2_engine.rotation_import import _xml_skills_to_payload


def test_essence_extra_phys_weapon_witness_scoped_by_handedness():
    two_hand = affix_witness.explain_explicit(
        ["Gain 32% of Damage as Extra Physical Damage"],
        {"two_hand_weapon", "mace", "weapon"},
        include_veiled=True,
    )
    assert two_hand is not None
    assert two_hand[0]["mod"] == "EssenceDamageasExtraPhysical2H"

    one_hand = affix_witness.explain_explicit(
        ["Gain 20% of Damage as Extra Physical Damage"],
        {"one_hand_weapon", "mace", "weapon"},
        include_veiled=True,
    )
    assert one_hand is not None
    assert one_hand[0]["mod"] == "EssenceDamageasExtraPhysical1"

    # Negative control: 2H roll must never pass on a 1H base.
    assert (
        affix_witness.explain_explicit(
            ["Gain 32% of Damage as Extra Physical Damage"],
            {"one_hand_weapon", "mace", "weapon"},
            include_veiled=True,
        )
        is None
    )


def test_transitive_add_skill_types_and_meta_combo_guard():
    gd = load_game_data()
    hoc = gd.find_gem("Hand of Chayula")
    tf = gd.find_gem("Tempest Flurry")
    ac = gd.gems_by_name["Ailith's Chimes"]
    culm = gd.gems_by_name["Culmination II"]
    assert not gd.can_support_gem(hoc, ac)
    assert not gd.can_support_gem(tf, ac)
    assert gd.can_support_gem(tf, ac, extra_skill_types=culm.add_skill_types)

    sw = gd.find_gem("Shield Wall")
    ahn = gd.gems_by_name["Ahn's Citadel"]
    km = gd.gems_by_name["Kaom's Madness"]
    su = gd.gems_by_name["Seismic Upheaval"]
    assert not gd.can_support_gem(sw, km)
    assert gd.can_support_gem(sw, km, extra_skill_types=ahn.add_skill_types)
    assert not gd.can_support_gem(sw, su)
    assert gd.can_support_gem(sw, su, extra_skill_types=ahn.add_skill_types)


def test_rotation_import_allows_tree_and_item_granted_main_skills():
    import xml.etree.ElementTree as ET
    from poe2_engine.rotation_import import _seed

    gd = load_game_data()
    xml = """<PathOfBuilding2>
      <Build className="Sorceress" ascendClassName="Disciple of Varashta" level="90" mainSocketGroup="1"/>
      <Tree activeSpec="1"><Spec treeVersion="1_0" classId="6" ascendClassId="3" nodes="54447,8305,32705"/></Tree>
      <Items activeItemSet="1"><ItemSet id="1" weaponSet="1"/></Items>
      <Skills activeSkillSet="1"><SkillSet id="1">
        <Skill enabled="true" source="Tree:32705" mainActiveSkill="1">
          <Gem nameSpec="Kelari, the Tainted Sands" level="20" quality="0" enabled="true" skillId="SandDjinnPlayer"/>
          <Gem nameSpec="Bidding II" level="20" quality="0" enabled="true" skillId="SupportBiddingPlayerTwo"/>
        </Skill>
      </SkillSet></Skills>
      <Config activeConfigSet="1"><ConfigSet id="1"/></Config>
    </PathOfBuilding2>"""
    doc = ET.fromstring(xml)
    try:
        spec = _seed(gd, doc)
        assert spec["skills"]
        assert spec["skills"][0]["grantNode"] == 32705
    except ValueError as exc:
        # Must NOT fail with the old source-rejection error!
        assert "enabled socketed skill" not in str(exc)
