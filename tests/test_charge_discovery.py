from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from poe2_engine.charge_discovery import charge_producers, discover_charge_setup, hand_candidates
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import giants_blood_weapon_types, synthesize_gear_plan
from poe2_engine.pob_runtime import GroupWitness
from poe2_engine.synergy import get_synergy_graph


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_exclusion_reason_preserves_ranking(gd):
    skill = gd.find_gem("Eviscerate")
    log = {}
    plain = gd.get_compatible_supports(skill, limit=999)
    traced = gd.get_compatible_supports(skill, limit=999, exclusion_log=log)
    assert plain == traced
    assert gd.can_support_gem(skill, gd.find_gem("Medved's Felling"))
    assert log["Medved's Felling"] == "lose life based on your rage"
    assert "Medved's Felling" not in {g.name for g in traced}
    paid = gd.get_compatible_supports(skill, limit=999, price_rage_life=True)
    assert "Medved's Felling" in {g.name for g in paid}


def test_matching_two_hand_bases_and_charge_producers(gd):
    skill = gd.find_gem("Eviscerate")
    assert giants_blood_weapon_types(skill, gd, 95) == ("Two Hand Sword",)
    assert not giants_blood_weapon_types(gd.find_gem("Ice Shot"), gd, 95)
    assert not giants_blood_weapon_types(skill, gd, 0)
    for name in ("Eviscerate", "Slicing Winds"):
        gem = gd.find_gem(name)
        assert "Engage" in charge_producers(gd, gem)
        graph = get_synergy_graph(gd)
        pair = graph.resolve_combo_partner(gem, weapon_type="Two Hand Sword")
        assert pair.partner_skill == "Engage" and not pair.partner_supports
        assert graph.resolve_combo_partner(gem, one_button=True) is None
    assert "Greentusk" in set(hand_candidates(gd, gd.find_gem("Engage")))
    assert not list(hand_candidates(gd, gd.find_gem("Disengage")))
    gear = synthesize_gear_plan(gd, skill, "endgame", 95, dual_wield=True,
                                weapon_type_override="Two Hand Sword")
    assert gear.dual_wield and gear.weapon_type == "Two Hand Sword"


def test_charge_proposal_needs_actual_hit_eligibility(gd):
    original = {"nodes": [50042], "items": [], "skills": [{"gems": [{"name": "Engage"}]}]}
    snapshot = deepcopy(original)
    economy = EconomySnapshot("Test", 0, unique_prices_divine={"Greentusk": 1})
    hit = GroupWitness(index=1, label="", gem_name="Engage", weapon_set=2,
                       applies_parried_on_hit=True, preserves_parried_on_hit=True,
                       counts_as_consuming_parried=True, frenzy_on_parried_consumption=3,
                       speed=2, hit_chance=92, life_cost=5)
    stats = NS(disabled_item_slots=[], spirit_unreserved=0, mana=10, life=10, str_val=10,
               dex_val=10, int_val=10, req_str=10, req_dex=10, req_int=10)

    def evaluate(spec):
        active = spec["activeWeaponSet"]
        assert spec["mainSocketGroup"] == 1 and not spec["config"].get("useFrenzyCharges")
        assert [i["slot"] for i in spec["items"] if "Greentusk" in i["raw"]] == [
            f"Weapon {hand}{' Swap' if active == 2 else ' Set 3'}" for hand in (1, 2)]
        return NS(ok=True, stats=stats, active_weapon_set=active,
                  group_witnesses=[replace(hit, weapon_set=active if hit.weapon_set == 2 else 1)])

    def search(spec=original, budget=2):
        return list(discover_charge_setup(NS(evaluate_spec=evaluate), gd, spec,
                                          gd.find_gem("Eviscerate"), economy, budget))

    assert search()[0].charges_per_trigger == 3 and search()[0].weapon_set == 3
    repeated = [{"slot": "Weapon 1", "raw": "Own Axe"}, {"slot": "Weapon 1 Swap", "raw": "Own Axe"}]
    assert search(dict(original, nodes=[], items=repeated))[0].weapon_set == 2, "it only repeats the first set"
    assert not search(dict(original, nodes=[], items=[*repeated[:1], {"slot": "Weapon 1 Swap", "raw": "A Wand"}]))
    assert not search(dict(original, nodes=[], activeWeaponSet=2))
    assert not search(budget=1.99)
    assert not search(dict(original, one_button=True))
    assert not search(dict(original, items=[{"slot": "Weapon 1 Set 3"}]))
    assert not search(dict(original, weaponSets={"5": 3}))
    for obj, attr, value in [(hit, "weapon_set", 1), (hit, "life_cost", 10),
                              (hit, "hit_chance", 0), (hit, "counts_as_consuming_parried", False),
                              (hit, "applies_parried_on_hit", False), (stats, "req_dex", 11),
                              (stats, "disabled_item_slots", ["Weapon 2 Set 3"])]:
        previous = getattr(obj, attr)
        setattr(obj, attr, value)
        assert not search()
        setattr(obj, attr, previous)
    assert original == snapshot



@pytest.mark.parametrize("skill, paid", [("Eviscerate", True), ("Eviscerate", False), ("Glacial Lance", False)])
def test_training_and_rescoring_attack_packs_with_the_same_weapons_and_charges(gd, skill, paid):
    """A fresh gear plan repeats the main weapons in the second set, a restored one holds those of the charge setup."""
    from poe2_engine.charge_discovery import equip_charge_setup
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.rotation_optimizer import main_weapon_set, optimize_clear_rotation

    gem, engage = gd.find_gem(skill), gd.find_gem("Engage")
    fresh = synthesize_gear_plan(gd, gd.find_gem("Eviscerate"), "endgame", 95, dual_wield=True,
                                 weapon_type_override="One Hand Sword")
    shared, first, second = (int(n) for n in list(gd.main_graph)[:3])
    spec = {"skills": [{"gems": [{"name": gem.name}]}, {"gems": [{"name": engage.name}]}], "config": {}, "level": 95,
            "items": deepcopy(fresh.items), "weaponSets": {str(first): 1, str(second): 2}}
    assert main_weapon_set(None) == main_weapon_set(spec) == 1
    assert equip_charge_setup(gd, spec, {"item": "Greentusk", "weapon_set": 2, "skill": engage.name})
    assert main_weapon_set(spec) == 1 and main_weapon_set({"skills": [{"set1": False, "set2": True}]}) == 2
    restored = replace(fresh, items=deepcopy(spec["items"]))
    asked = []

    def evaluate(s):
        suffix = {1: "", 2: " Swap"}[s["activeWeaponSet"]]
        weapons = [i["raw"] for i in s["items"] if i["slot"] in (f"Weapon 1{suffix}", f"Weapon 2{suffix}")]
        asked.append((s["skills"][0]["gems"][0]["name"], weapons, sorted(s["nodes"]), s["config"]))
        return EvaluationResult(True, 95, "", "", "", 0, 0, BuildStats.from_dict({
            "speed": 2, "effectiveDPS": 1e6, "life": 2000, "removableFrenzy": s["config"].get("overrideFrenzyCharges", 0)}))
    source = GroupWitness(index=2, label="", gem_name="Engage", weapon_set=2, speed=2, hit_chance=100, life_cost=50,
                          counts_as_consuming_parried=True, applies_parried_on_hit=True, frenzy_on_parried_consumption=3)
    earned = {"useFrenzyCharges": True, **({"overrideFrenzyCharges": 3} if paid else {})}

    def pack_inputs(plan):
        asked.clear()
        options = []
        optimize_clear_rotation(
            NS(evaluate_spec=evaluate, score_supports=lambda **_: {}), gd, gd.find_class(9),
            gd.find_ascendancy(gd.find_class(9), "Tactician"), BUDGET_TIERS["endgame"], gem, [], [], plan,
            NS(main_nodes=[shared, first], weapon_set1_nodes=[first], weapon_set2_nodes=[second], ascendancy_nodes=[],
               attribute_choices={}, ws2_evaluation=None, evaluation=NS(group_witnesses=[source] if paid else [])),
            earned, kept_partner_gem=engage, verified_spec=spec, options=options)
        return deepcopy(asked), [(o[0] and o[0].name, o[1].stats, o[2]) for o in options]

    trained, options = pack_inputs(fresh)
    assert trained and (trained, options) == pack_inputs(restored)
    assert [st.use_setup_seconds > 0 for name, st, _ in options if name is None] == ([paid] if paid or skill != "Eviscerate" else [])
    own = [i["raw"] for i in fresh.items if i["slot"] in ("Weapon 1", "Weapon 2")]
    assert all(weapons == own and nodes == sorted([shared, first]) for _, weapons, nodes, _ in trained)


def test_reassign_shared_attribute_only_if_every_occupied_set_can_afford_it():
    from poe2_engine.charge_discovery import _repair_travel
    probe = {"items": [{"slot": "Weapon 1 Swap"}], "weaponSets": {"1": 1}, "activeWeaponSet": 3,
             "attributeChoices": {"1": 1, "2": 1, "3": 2, "4": 123456}}
    probe["skills"] = [{"gems": [{"name": "Main"}], "set2": False},
                       {"gems": [{"name": "Other"}], "set2": True}]
    gd = NS(nodes={i: {"isAttribute": True} for i in range(1, 4)})
    margin = {1: 15, 2: 10, 3: -3}
    stats = NS(str_val=115, req_str=100, dex_val=110, req_dex=100, int_val=103, req_int=100,
               disabled_item_slots=[], spirit_unreserved=0)

    def evaluate(spec):
        active = spec["activeWeaponSet"]
        result = deepcopy(stats)
        if active == 2:
            assert spec["mainSocketGroup"] == 2
            result.str_val = 101
        return NS(ok=True, active_weapon_set=active, stats=result)

    result = _repair_travel(NS(evaluate_spec=evaluate), gd, probe, margin)
    assert result[0] == (("3", 3),)
    assert probe["attributeChoices"]["3"] == 2
    stats.dex_val = 101
    assert _repair_travel(NS(evaluate_spec=evaluate), gd, probe, margin) is None
