import pytest

from poe2_engine.herald_chains import explain_herald


def probe(**overrides):
    return {
        "attack": "Snipe", "mark": "Freezing Mark", "crit": 29.32,
        "direct": "Snipe", "shock": 0, "freezer": "Escape Shot", "freeze": 0,
        "electrocuter": "Lightning Arrow", "electrocute": 0,
        "bossDirect": "Snipe", "bossShock": 0, "bossRate": 1.06,
        "boltFreeze": 0, "lightningCanFreeze": False,
    } | overrides


@pytest.mark.parametrize("data", [
    {}, probe(), probe(mark=""), probe(mark="Sniper's Mark", crit=0),
    probe(mark="Bloodhound's Mark", freeze=100), probe(mark="Voltaic Mark", electrocute=20),
    probe(freeze=99, lightningCanFreeze=True, boltFreeze=200),
])
def test_no_start_no_chain(data):
    assert explain_herald(data, True, True) is None


@pytest.mark.parametrize("data,action", [
    (probe(mark="Sniper's Mark"), "Critically hit"),
    (probe(freeze=105), "Freeze the marked"),
    (probe(mark="Voltaic Mark", electrocute=100), "Electrocute"),
])
def test_linked_mark_activates_before_ground_and_kill(data, action):
    result = explain_herald(data, False, False)
    assert result["scope"] == "mapping"
    activate, ground, kill, bolts = result["steps"]
    assert action in activate and "6s" in ground and "non-Herald attack hit" in kill
    assert "cannot Shock" in bolts and "no sustained boss DPS" in result["note"]
    assert "dps_lift" not in result


def test_direct_shock_is_independent_of_freezing_mark():
    result = explain_herald(probe(shock=28.79, bossShock=20.19), True, False)
    assert "28.79%" in result["steps"][0] and "20.19%" in result["note"]
    assert "Charged Mark" not in result["pieces"]
    assert "Freezing Mark activation is unproven" in result["note"]


def test_three_dragons_bolt_needs_an_independent_start_and_enough_buildup():
    data = probe(shock=32, lightningCanFreeze=True, boltFreeze=1.64)
    weak = explain_herald(data, True, True)
    assert "1.64%" in weak["note"] and "The Three Dragons" not in weak["pieces"]
    strong = explain_herald(data | {"boltFreeze": 100}, True, True)
    assert "The Three Dragons" in strong["pieces"] and "new marked enemy" in strong["steps"][-1]
    assert "The Three Dragons" not in explain_herald(data | {"boltFreeze": 100}, True, False)["pieces"]
