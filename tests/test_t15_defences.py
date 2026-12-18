"""Regression tests for the T15 defence audit."""

from types import SimpleNamespace

import networkx as nx
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.pob_runtime import EvaluationResult
from poe2_engine.tree_optimizer import _eligible_keystones, _explore_beneficial_keystones


@pytest.fixture(scope="module")
def data():
    return load_game_data()


def _result(ehp, deflection=30):
    return EvaluationResult.from_raw({
        "ok": True,
        "stats": {"totalEHP": ehp, "effectiveDPS": 50000, "energyShield": 3500, "deflectChance": deflection},
    })


@pytest.mark.parametrize("keystone", ["Chaos Inoculation", "Eldritch Battery", "Glancing Blows"])
@pytest.mark.parametrize("ehp,without_score,keep", [(6000, 40, False), (10000, 70, False), (11000, 40, True)])
def test_optional_keystone_must_improve_its_own_route(data, keystone, ehp, without_score, keep):
    # The route and keystone combined beat the starting tree. Isolate the last
    # point so an expensive defence loss cannot hide behind a strong connector.
    graph = nx.Graph([(1, 2), (2, 3), (1, 4), (4, 19288)])
    nodes = {1: {}, 2: {}, 3: {}, 4: {}, 19288: {"name": keystone, "isKeystone": True}}
    if keystone == "Glancing Blows":
        nodes[19288]["stats"] = ["Chance to Evade is Unlucky", "Chance to Deflect is Lucky"]

    def evaluate(main, asc, attr):
        assert 4 in main
        if 19288 in main:
            return _result(ehp), None, 60
        return _result(10000), None, without_score

    main, *_ = _explore_beneficial_keystones(
        SimpleNamespace(nodes=nodes), graph, 1, data.find_gem("Ethereal Knives"),
        "es_hybrid", 2, [], [2, 3], {}, _result(8000), None, 30, [], evaluate,
    )
    assert (19288 in main) == keep


def test_current_glancing_blows_requires_deflection_not_a_shield(data):
    gem = data.find_gem("Gas Arrow")
    assert "Glancing Blows" in _eligible_keystones(
        gem, "life_evasion", _result(8000), weapon_type="Bow", glancing_uses_deflect=True,
    )
    assert "Glancing Blows" not in _eligible_keystones(
        gem, "life_evasion", _result(8000, 0), has_shield=True, glancing_uses_deflect=True,
    )


def test_endgame_gear_fills_only_spare_defensive_prefixes(data):
    def gear_for(name, profile):
        plan = synthesize_gear_plan(
            data, data.find_gem(name), tier_name="endgame", char_level=95,
            defense_profile_override=profile,
        )
        return {it["slot"]: it["raw"] for it in plan.items}

    swarm = gear_for("Ravenous Swarm", "es_hybrid")
    assert "+320 to Armour" in swarm["Belt"]
    for slot in ("Ring 1", "Ring 2"):
        assert swarm[slot].count("to Evasion Rating") == 1
    armoured = gear_for("Sunder", "life_armour")
    assert armoured["Belt"].count("to Armour") == 1
