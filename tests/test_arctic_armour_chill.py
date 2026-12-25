"""A reactive reservation does not witness contact on the current enemy."""
import base64
import json
import zlib
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from poe2_engine.audit import audit_site_exports
from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import _build_spec_dict, infer_earned_config
from poe2_engine.pob_optimizer import _upsert_xml_config_inputs
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
from poe2_engine.verifier import verify_build_spec, witness_earned_config


CHILL = "conditionEnemyChilled"


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.mark.parametrize("one_button", [False, True])
@pytest.mark.parametrize("no_cold", [False, True])
def test_arctic_armour_reservation_never_proves_chill(gd, one_button, no_cold):
    main = gd.find_gem("Fireball")
    spirit = [gd.find_gem("Arctic Armour")]
    stats = BuildStats.from_dict({"dealNoCold": no_cold, "activeBuffs": ["Arctic Armour"]})
    reactive = GroupWitness(2, "Spirit", "Arctic Armour", is_reservation=True, speed=4, freeze_buildup_per_use=80)
    stale = {CHILL: True}
    opts = dict(one_button=one_button, group_witnesses=[reactive])
    inferred = infer_earned_config(stale, main, spirit, [], stats, **opts)
    witnessed, _ = witness_earned_config(stale, main, spirit, [], stats, game_data=gd, **opts)
    for cfg in (inferred, witnessed):
        assert not cfg.get(CHILL)
        assert not cfg.get("conditionEnemyFrozen")
    assert stale == {CHILL: True}


@pytest.mark.parametrize("state", ["enabled", "disabled", "off_set", "focus", "invalid_weapon"])
def test_fireball_does_not_inherit_reactive_chill(gd, state):
    stats = BuildStats.from_dict({"life": 2000, "equippedWeapon1Type": "Wand", "effectiveDPS": 50000})
    ev = EvaluationResult(ok=True, character_level=90, class_name="Witch", ascendancy_name="Infernalist",
                          main_skill_name="Fireball", used_passives=90, used_ascendancy=8, stats=stats)
    worker = SimpleNamespace(evaluate_spec=lambda *_a, **_kw: ev)
    group = dict(enabled=state != "disabled", set1=state != "off_set", gems=[{"name": "Arctic Armour"}])
    if state == "focus":
        group["gems"].append({"name": "Elemental Focus"})
    spec = dict(nodes=[], items=[], mainSocketGroup=1, activeWeaponSet=1,
                skills=[{"gems": [{"name": "Fireball"}]}, group])
    if state == "invalid_weapon":
        # Arctic Armour has no weapon restriction. Wind Dancer does.
        spec["skills"].append({"gems": [{"name": "Wind Dancer"}]})
    report = verify_build_spec(worker, gd, spec, gd.find_gem("Fireball"))
    assert not report.witnessed_config.get(CHILL)
    assert ("incompatible_spirit_skill_weapon:Wind Dancer:Wand" in report.hard_violations) == (state == "invalid_weapon")


def test_independent_cold_hit_still_earns_chill(gd):
    main = gd.find_gem("Comet")
    spirit = [gd.find_gem("Arctic Armour")]
    stats = BuildStats.from_dict({"coldDPS": 1000})
    earned = lambda chance: witness_earned_config({}, main, spirit, [], stats, game_data=gd, group_witnesses=[
        GroupWitness(1, "Main", "Comet", speed=1, chill_chance=chance)])[0].get(CHILL)
    assert earned(100)
    assert not earned(0), "the client ignores a Chill below 30%"
    assert infer_earned_config({}, main, spirit, [], stats)[CHILL]


def test_elemental_focus_does_not_keep_stale_flags_from_arctic_armour(gd):
    cls = next(c for c in gd.classes.values() if c.name == "Druid")
    asc = next(a for a in cls.ascendancies if a.name == "Shaman")
    gear = SimpleNamespace(weapon_type="Wand", defense_profile="ci_es", offense_profile="hit_crit",
                           items=[], jewel_raw="", unique_jewel_raw="", character_runes=[], skill_minion_id="",
                           estimated_divines=0)
    cfg = {CHILL: True, "conditionEnemyFrozen": True}
    spec = _build_spec_dict(cls, asc, 90, gd.find_gem("Fireball"), [gd.find_gem("Elemental Focus")],
                            [gd.find_gem("Arctic Armour")], gear, [], {}, 20, 20, cfg, game_data=gd)
    assert not spec["config"].get(CHILL)
    assert not spec["config"].get("conditionEnemyFrozen")
    assert cfg[CHILL]


def test_herald_of_ice_does_not_freeze_a_pack(gd):
    """The explosion of Fragmentation Rounds needs a Frozen enemy, and its own fragments never Freeze."""
    cls = next(c for c in gd.classes.values() if c.name == "Ranger")
    asc = next(a for a in cls.ascendancies if a.name == "Deadeye")
    gear = SimpleNamespace(weapon_type="Crossbow", defense_profile="ci_es", offense_profile="elemental_hit",
                           items=[], jewel_raw="", unique_jewel_raw="", character_runes=[], skill_minion_id="",
                           estimated_divines=0)

    def part(spirit, config):
        spec = _build_spec_dict(cls, asc, 90, gd.find_gem("Fragmentation Rounds"), [], [gd.find_gem(s) for s in spirit],
                                gear, [], {}, 20, 20, config, game_data=gd)
        return spec["skills"][0]["gems"][0].get("statSet") or 1, bool(spec["config"].get("conditionEnemyFrozen"))

    pack = {"enemyIsBoss": "None"}
    assert part([], pack) == part(["Herald of Ice"], pack) == (1, False)
    assert part([], {**pack, "conditionEnemyFrozen": True}) == (2, True)


@pytest.mark.parametrize("secondary, invalid", [("Arctic Armour", True), ("Frost Bomb", False)])
@pytest.mark.parametrize("label", ["Utility", "Trigger"])
def test_export_audit_checks_secondary_source(tmp_path, gd, secondary, invalid, label):
    xml = f"""<PathOfBuilding><Skills>
      <Skill label="Main Skill"><Gem nameSpec="Fireball"/><Gem nameSpec="Elemental Focus"/></Skill>
      <Skill label="{label}"><Gem nameSpec="{secondary}"/></Skill>
      </Skills><Config><Input name="{CHILL}" boolean="true"/></Config></PathOfBuilding>"""
    code = base64.urlsafe_b64encode(zlib.compress(xml.encode())).decode()
    (tmp_path / "example.json").write_text(json.dumps({"pobCode": code}), encoding="utf-8")
    report = audit_site_exports(tmp_path, gd)
    assert bool(report.violations.get("ele_focus_unearned_ailment")) == invalid


@pytest.mark.parametrize("setting", ["true", "false"])
def test_manual_xml_chill_is_preserved_when_no_auto_chill_is_earned(gd, setting):
    xml = f'<PathOfBuilding><Config><Input name="{CHILL}" boolean="{setting}"/></Config></PathOfBuilding>'
    cfg = infer_earned_config({}, gd.find_gem("Fireball"), [gd.find_gem("Arctic Armour")], [])
    updated = ET.fromstring(_upsert_xml_config_inputs(xml, cfg))
    assert updated.find(f'.//Input[@name="{CHILL}"]').get("boolean") == setting
