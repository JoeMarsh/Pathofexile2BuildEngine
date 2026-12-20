"""Weapon swaps and ascendancy grants in generated and imported builds."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import _build_spec_dict
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.verifier import verify_build_spec


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.mark.parametrize("weapon, allowed", [("Wand", False), ("Quarterstaff", True)])
def test_final_spec_rechecks_reservations_after_a_gear_change(gd, weapon, allowed):
    cls = next(c for c in gd.classes.values() if c.name == "Druid")
    asc = next(a for a in cls.ascendancies if a.name == "Shaman")
    gear = SimpleNamespace(
        weapon_type=weapon, defense_profile="ci_es", offense_profile="hit_crit",
        items=[], jewel_raw="", unique_jewel_raw="", character_runes=[], skill_minion_id="", estimated_divines=0,
    )
    selected = [gd.find_gem("Wind Dancer"), gd.find_gem("Mana Remnants")]
    spec = _build_spec_dict(cls, asc, 90, gd.find_gem("Comet"), [], selected, gear, [], {}, 20, 20, {}, game_data=gd)
    names = {group["gems"][0]["name"] for group in spec["skills"]}
    assert ("Wind Dancer" in names) is allowed
    assert "Mana Remnants" in names
    assert len(selected) == 2


@pytest.mark.parametrize("active, ci", [(True, True), (False, False)])
def test_verifier_flags_active_weapon_conflicts_and_unusable_form(gd, active, ci):
    comet = gd.find_gem("Comet")
    stats = replace(BuildStats.from_dict({}), equipped_weapon1_type="Wand",
                    allocated_keystones=["Chaos Inoculation"] if ci else [],
                    life=1 if ci else 1500, energy_shield=4000, effective_dps=50000, speed=1)
    ev = EvaluationResult(ok=True, character_level=90, class_name="Witch", ascendancy_name="Infernalist",
                          main_skill_name="Comet", used_passives=90, used_ascendancy=8, stats=stats)
    worker = SimpleNamespace(evaluate_spec=lambda *_a, **_kw: ev)
    spec = {
        "nodes": [25239], "items": [], "mainSocketGroup": 1, "activeWeaponSet": 1,
        "skills": [{"gems": [{"name": "Comet"}]}, {"gems": [{"name": "Wind Dancer"}], "set1": active}],
    }
    report = verify_build_spec(worker, gd, spec, comet, run_partner_ablation=False, inspect_roundtrip_xml=False)
    assert ("incompatible_spirit_skill_weapon:Wind Dancer:Wand" in report.hard_violations) is active
    assert ("unusable_granted_skill:Demon Form:Chaos Inoculation" in report.warnings) is ci


def test_allocated_grants_and_generators_do_not_prove_activation(gd):
    from poe2_engine.optimizer import infer_earned_config, _default_stat_set_for_gem
    from poe2_engine.verifier import witness_earned_config

    gem = gd.find_gem("Comet")
    stats = replace(BuildStats.from_dict({}), allocated_asc_notables=["...and I shall rage", "Refracted Infusion"])
    spirit = [gd.find_gem("Siphon Elements")]
    stale = {"Unbound": True, "conditionInfusionConsumedRecently": True}
    witnessed, _ = witness_earned_config(stale, gem, spirit, [], stats, game_data=gd)
    for config in (witnessed, infer_earned_config(stale, gem, spirit, [], stats)):
        assert not config.get("Unbound")
        assert not config.get("conditionInfusionConsumedRecently")
    assert _default_stat_set_for_gem(gem, "hit_crit", has_infusion=True) == 1
