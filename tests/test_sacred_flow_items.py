from types import SimpleNamespace
from poe2_engine.gear import generated_loadout_items


def test_sacred_flow_only_clears_generated_charms_on_allocated_node():
    data = SimpleNamespace(nodes={11: {"name": "Sacred Flow"}})
    items = [{"slot": "Charm 1"}, {"slot": "Flask 1"}, {"slot": "Weapon 1"}]
    assert generated_loadout_items(items, {11}, data) == items[1:]
    assert generated_loadout_items(items, {12}, data) == items
    assert len(items) == 3
