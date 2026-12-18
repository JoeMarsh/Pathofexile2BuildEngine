"""Discovery must distinguish a screened component from an actual loadout trial."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from poe2_engine.discovery_trace import caster_layout, gear_record, item_snapshots


@pytest.fixture(autouse=True)
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))


def test_layouts_respect_restrictions_and_available_families(monkeypatch):
    from poe2_engine import gear

    monkeypatch.setattr(gear, "_weapon_type_for_skill", lambda gem, gd: "Wand")
    gd = SimpleNamespace(bases_by_type={k: [1] for k in ("Staff", "Shield", "Sceptre")})
    gem = SimpleNamespace(tags=["spell"], weapon_types=[])
    assert [caster_layout(gd, gem, i) for i in range(4)] == [
        (None, None), ("Staff", None), ("Wand", "Shield"), ("Wand", "Sceptre")]
    gd.bases_by_type = {}
    assert caster_layout(gd, gem, 1) == (None, None)
    gem.weapon_types = ["Wand"]
    gd.bases_by_type["Staff"] = [1]
    assert caster_layout(gd, gem, 1) == (None, None)


def test_different_rare_base_is_not_a_test_of_the_roll():
    from discovery_preferences import decision
    from discovery_benchmark import scope

    gear = SimpleNamespace(items=[dict(slot="Helmet", raw="Rarity: RARE\nCrown\nCap\n+10 to Strength")],
                           weapon_type="Wand", rare_tier="endgame", defense_profile="es",
                           offense_profile="hit", estimated_divines=30)
    goal = dict(kind="item", name="Helmet", gear={"Helmet": "Rarity: RARE\nOther\nHood\n+20 to Strength"})
    call = dict(winner="Cap", scores={"Cap": [3, 10, 4], "Hood": [2, 20, 6]},
                filtered={}, rule="defence_then_level", level_cap=95)
    assert decision({}, goal) == []
    record = gear_record(gear, [], "Wand", "Shield")
    assert record["offhand"] == "Shield"
    selection = dict(synthesis=record, final_items=item_snapshots(gear.items))
    trial = dict(discovery=dict(selection=selection))
    assert scope(goal, decision(trial, goal)) == "synthesis_only"
    record["bases"].append(call)
    events = decision(trial, goal)
    assert scope(goal, events) == "base_screen"
    assert not any(e["exact_roll_tested"] for e in events)
    assert events[1]["winner_score"] > events[1]["score"]
    call["winner"] = "Unrelated"
    assert scope(goal, decision(trial, goal)) == "synthesis_only"


def test_graph_evidence_never_implies_a_utility_trial():
    from discovery_preferences import decision
    from discovery_benchmark import scope

    goal = dict(kind="utility_links", name="Other", links=["Extra"])
    selection = dict(partner_routes={"Other": dict(status="no_graph_edge")})
    trial = dict(discovery=dict(selection=selection))
    assert scope(goal, decision(trial, goal)) == "graph_only"
    selection["spell_delivery"] = dict(trials=[dict(host="Other", status="missed_payment")])
    events = decision(trial, goal)
    assert events[-1]["result"] == "missed_payment"
    assert scope(goal, events) == "component_or_inventory"


def test_show_threshold_and_incumbent_without_claiming_joint_test():
    from discovery_preferences import decision
    from discovery_benchmark import scope

    goal = dict(kind="main_links", name="Main", links=["Target", "Extra"])
    screen = dict(skill="Main", selected=["Preferred"], exclusions={}, damage={},
                  stack=[dict(support="Target", status="below_gain", incumbent=["Preferred"],
                              dps=100.1, threshold=100.2)])
    trial = dict(discovery=dict(screens=[screen]))
    events = decision(trial, goal)
    assert events[0]["evidence"]["threshold"] == 100.2
    assert scope(goal, events) == "component_or_inventory"
    screen["skill"] = "Other"
    assert not decision(trial, goal)


def test_missing_offhand_and_magic_names_only_explain_layout():
    from discovery_preferences import decision
    from discovery_benchmark import scope

    items = item_snapshots([dict(slot="Weapon 1", raw="Rarity: RARE\nItem\nStaff"),
                            dict(slot="Charm 1", raw="Rarity: MAGIC\nAlpha Charm")])
    trial = dict(discovery=dict(selection=dict(synthesis=dict(items=items, weapon="Staff"))))
    for slot, raw in [("Weapon 2", "Rarity: RARE\nItem\nFocus"), ("Charm 1", "Rarity: MAGIC\nBeta Charm")]:
        goal = dict(kind="item", name=slot, gear={slot: raw})
        events = decision(trial, goal)
        assert scope(goal, events) == "synthesis_only"
        assert not events[0]["exact_roll_tested"]
