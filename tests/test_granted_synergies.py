"""Use the extracted PoB data to verify discovery and source-gated socketing."""

from dataclasses import replace
import xml.etree.ElementTree as ET

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import GearPlan
from poe2_engine.granted_synergies import _TRAPS_IN_TURN, append_granted_groups, discovery_blueprints, proven_notable
from poe2_engine.pob_optimizer import _infer_weapon_type, _main_weapon_set
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def socket(gd, main, *, nodes=(), items=(), one_button=False, groups=None, level=95, active=1):
    skills = [] if groups is None else groups
    gear = GearPlan(list(items), 0.0, main.weapon_types[0], "ci_evasion_es")
    append_granted_groups(gd, main, gear, list(nodes), level, 20, 20, one_button, skills, active)
    return skills


@pytest.mark.parametrize("asc,main_name,grant,setup", [
    ("Acolyte of Chayula", "Blade Vortex", "Herald of Chayula", "Whirling Blades"),
    ("Infiltrator", "Shrapnel Trap", "Dart Traps", "Cluster Trap"),
    ("Infiltrator", "Freezing Trap", "Dart Traps", "Cluster Trap"),
])
def test_ascendancy_source_required(gd, asc, main_name, grant, setup):
    main = gd.gems_by_name[main_name]
    seed, = discovery_blueprints(gd, asc, main)
    assert seed["label"] == grant
    assert seed["main_skill"] == main_name and seed["ascendancy_name"] == asc
    nid = next(n for n in gd.ascendancy_graphs[asc]
               if gd.nodes[n].get("name") == seed["required_ascendancy_notable"])
    assert not any(group.get("grantNode") for group in socket(gd, main))
    skills = socket(gd, main, nodes=[nid])
    # A trap may bring up to two more traps, thrown in turn.
    in_turn = [n for n in _TRAPS_IN_TURN if n != main_name][:2] if "trap" in main.tags else []
    assert [group["gems"][0]["name"] for group in skills] == [grant, setup, *in_turn]
    assert skills[0]["grantNode"] == nid
    assert all(not group["includeInFullDPS"] for group in skills)
    for group in skills:
        active, *supports = group["gems"]
        assert supports
        assert all(gd.can_support_gem(gd.gems_by_name[active["name"]], gd.gems_by_name[s["name"]])
                   for s in supports)
    # Duplicating the same source must not duplicate groups.
    assert len(socket(gd, main, nodes=[nid], groups=skills)) == 2 + len(in_turn)
    automatic, = socket(gd, main, nodes=[nid], one_button=True)
    assert automatic["gems"][0]["name"] == grant


def test_copy_grant_replaces_fallback_only_when_equipped(gd):
    main = gd.gems_by_name["Gas Arrow"]
    seed, trail = discovery_blueprints(gd, "Infiltrator", main)
    unique, = seed["locked_uniques"]
    assert unique == "The Flame of Hope"
    assert trail["locked_uniques"] == [unique, "Birth of Fury"]
    boots = dict(slot="Boots", raw=gd.uniques_by_name["Birth of Fury"]["raw"])
    ground, = socket(gd, main, items=[boots], one_button=True)
    assert ground["grantSlot"] == "Boots" and ground["gems"][0]["name"] == "Flamewalker"
    assert not ground["includeInFullDPS"]
    assert not socket(gd, main, items=[dict(slot="Boots", raw="Drop Ignited Ground while moving")])
    assert not socket(gd, gd.find_gem("Ice Shot"), items=[boots])
    item = dict(slot="Weapon 1", raw=gd.uniques_by_name[unique]["raw"])
    assert not socket(gd, main, items=[dict(item, slot="Weapon 1 Swap")])
    swapped, = socket(gd, main, items=[dict(item, slot="Weapon 1 Swap")], active=2)
    assert swapped["grantSlot"] == "Weapon 1 Swap"
    assert not socket(gd, main, items=[item], one_button=True)
    groups = [dict(label="Amplifier (Tornado Shot)", gems=[dict(name="Tornado Shot")])]
    copier, = socket(gd, main, items=[item], groups=groups)
    assert copier["grantSlot"] == "Weapon 1"
    assert copier["gems"][0]["name"] == "Blazing Vortex"
    assert copier["gems"][0]["statSet"] == 2
    assert not copier["includeInFullDPS"]


def test_mechanic_detection_uses_skill_data_and_respects_weapon(gd):
    unrelated = gd.gems_by_name["Lightning Arrow"]
    assert not discovery_blueprints(gd, "Infiltrator", unrelated)
    gas = gd.gems_by_name["Gas Arrow"]
    renamed = replace(gas, name="Another detonatable projectile")
    assert discovery_blueprints(gd, "Infiltrator", renamed)
    crossbow, = discovery_blueprints(gd, "Infiltrator", replace(renamed, weapon_types=["Crossbow"]))
    assert crossbow["locked_uniques"] == ["Birth of Fury"]
    grenade, = discovery_blueprints(gd, "Infiltrator", gd.find_gem("Gas Grenade"))
    assert grenade["locked_uniques"] == ["Birth of Fury"]
    assert not discovery_blueprints(gd, "Infiltrator", gd.find_gem("Pestilent Volley"))
    assert not discovery_blueprints(gd, "Infiltrator", gd.gems_by_name["Blade Vortex"])
    assert not socket(gd, gd.gems_by_name["Freezing Trap"], level=1)


@pytest.mark.parametrize("group,expected", [
    (dict(set1="false", set2="true", set3="true"), 3),
    (dict(set1="false", set2="true", set3="false"), 2),
    (dict(set1="true", set2="true", set3="false"), 1),
    (dict(source="Default Attack", slot="Weapon 1 Swap"), 2),
    (dict(source="Item:1:The Flame of Hope", slot="Weapon 1 Set 3"), 3),
])
def test_source_and_skill_restrictions_override_item_set_if_required(group, expected):
    items = ET.fromstring('<Items activeItemSet="2"><ItemSet id="1" weaponSet="1"/>'
                          '<ItemSet id="2" weaponSet="3" useSecondWeaponSet="true"/></Items>')
    assert _main_weapon_set(items, ET.Element("Skill", group)) == expected


def test_infer_third_weapon_set():
    inspection = dict(equippedSlots=[dict(slot="Weapon 1", type="Dagger"),
                                     dict(slot="Weapon 1 Set 3", type="Bow")])
    assert _infer_weapon_type(dict(inspection=inspection), None, 3) == "Bow"


def test_trigger_and_paid_setup_do_not_also_pay_manual_overhead(gd):
    main = gd.gems_by_name["Shrapnel Trap"]
    stats = BuildStats.from_dict(dict(speed=2, effectiveDPS=200))
    witnesses = [
        GroupWitness(1, "Main Skill", main.name, speed=2),
        GroupWitness(2, "Ascendancy (Dart Traps)", "Dart Traps"),
        GroupWitness(3, "Setup (Cluster Trap)", "Cluster Trap"),
    ]
    assert evaluate_paid_boss_cycle(main, [], stats, witnesses, gd).utility_overhead_frac == 0
    witnesses.append(GroupWitness(4, "Curse (Vulnerability)", "Vulnerability", is_curse=True))
    assert evaluate_paid_boss_cycle(main, [], stats, witnesses, gd).utility_overhead_frac > 0


def test_every_try_gets_a_granted_skill_that_a_verified_rule_pays(gd, monkeypatch):
    from poe2_engine import official_credit
    vortex = gd.gems_by_name["Blade Vortex"]
    assert proven_notable(gd, "Acolyte of Chayula", vortex) == "Herald of the Dreamer"
    assert not proven_notable(gd, "Deadeye", vortex), "no such notable there"
    # Dart Traps are offered as an experiment only, because their rule is unverified.
    assert not proven_notable(gd, "Infiltrator", gd.gems_by_name["Shrapnel Trap"])
    monkeypatch.setattr(official_credit, "allowed", lambda *a, **k: False)
    assert not proven_notable(gd, "Acolyte of Chayula", vortex)
