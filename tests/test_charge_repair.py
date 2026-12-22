from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace as NS

import pytest

from poe2_engine.charge_discovery import discover_charge_setup, equip_charge_setup
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_runtime import GroupWitness


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def original():
    return dict(nodes=[50042], items=[], level=95, skills=[
        {"gems": [{"name": "Eviscerate"}]}, {"gems": [{"name": "Engage"}]}])


def test_setup_buffs_exclude_kills_and_paid_supports():
    from poe2_engine.charge_discovery import _setup_buffs
    attack = NS(description="Hits with supported Skills boost your Attacks.", is_lineage=False)
    on_kill = NS(description="Killing with Hits boosts your Attacks.", is_lineage=False)
    lineage = NS(description=attack.description, is_lineage=True)
    catalog = NS(get_compatible_supports=lambda *a, **kw: [on_kill, attack, lineage])
    assert list(_setup_buffs(catalog, object(), NS(support_slots=1), 80)) == [attack]
    assert not list(_setup_buffs(catalog, object(), NS(support_slots=0), 80))


def find(gd, spec, budget, consumption=True):
    economy = EconomySnapshot("Test", 0, unique_prices_divine={"Greentusk": 1})

    def evaluate(probe):
        assert probe["mainSocketGroup"] == 2 and probe["activeWeaponSet"] == 3
        hit = GroupWitness(index=2, label="", gem_name="Engage", weapon_set=3,
                           applies_parried_on_hit=len(probe["items"]) == 2, preserves_parried_on_hit=True,
                           counts_as_consuming_parried=consumption, frenzy_on_parried_consumption=3,
                           speed=2, hit_chance=92, life_cost=5)
        st = NS(disabled_item_slots=[], spirit_unreserved=0, mana=10, life=10, str_val=10,
                dex_val=10, int_val=10, req_str=10, req_dex=10, req_int=10)
        return NS(ok=True, stats=st, active_weapon_set=3, group_witnesses=[hit])

    pristine = deepcopy(spec)
    results = list(discover_charge_setup(NS(evaluate_spec=evaluate), gd, spec, gd.find_gem("Eviscerate"),
                                         economy, budget, tier=BUDGET_TIERS["endgame"]))
    assert spec == pristine
    return [asdict(p) for p in results]


def test_partial_setup_preserves_rolls_and_only_buys_missing_hand(gd):
    spec = original()
    spec["items"].append({"slot": "Weapon 2 Set 3", "raw": "Rarity: UNIQUE\nGreentusk\nSanctuary Sword\n+13 to Dexterity"})
    preserved = deepcopy(spec["items"][0])
    assert not find(gd, spec, .99)
    proposal, = find(gd, spec, 1)
    assert proposal["additional_divines"] == 1
    assert equip_charge_setup(gd, spec, proposal)
    assert preserved in spec["items"] and len(spec["items"]) == 2
    assert not find(gd, spec, 10)
    spec["skills"].pop()
    proposal, = find(gd, spec, 0)
    assert proposal["additional_divines"] == 0
    assert equip_charge_setup(gd, spec, proposal)
    assert spec["skills"][-1]["gems"][0]["name"] == "Engage"
    assert len(spec["items"]) == 2 and preserved in spec["items"]


def test_an_imported_generator_is_bound_to_the_set_that_holds_the_pair(gd):
    from poe2_engine.charge_discovery import bind_worn_pair
    sword = "Rarity: UNIQUE\nGreentusk\nSanctuary Sword"
    spec = original()
    spec["skills"][1].update(set1=True, set2=True)
    spec["items"] = [{"slot": "Weapon 1 Swap", "raw": sword}]
    bind_worn_pair(gd, spec, gd.find_gem("Eviscerate"))
    assert spec["skills"][1]["set1"], "one sword is no pair"
    spec["items"].append({"slot": "Weapon 2 Swap", "raw": sword})
    bind_worn_pair(gd, spec, gd.find_gem("Eviscerate"))
    assert [spec["skills"][1][f"set{k}"] for k in (1, 2, 3)] == [False, True, False]


def test_one_sword_of_the_pair_is_never_enough(gd):
    assert not find(gd, original(), 1)
    assert not find(gd, original(), 2, consumption=False)
    assert find(gd, original(), 2)


def test_joint_repair_obeys_socket_and_weapon_constraints(gd):
    spec = original()
    spec["skills"][1]["enabled"] = False
    assert not find(gd, spec, 2)
    spec["skills"].pop()
    proposal, = find(gd, spec, 2)
    full = deepcopy(spec)
    full["skills"].extend([{"gems": [{"name": "Other"}]} for _ in range(8)])
    assert not find(gd, full, 2)
    assert not equip_charge_setup(gd, full, proposal)
    spec["items"].append({"slot": "Weapon 1 Set 3", "raw": "Rarity: NORMAL\nMesser"})
    assert not find(gd, spec, 2)
    assert not equip_charge_setup(gd, spec, proposal)
