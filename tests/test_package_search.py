"""Compatibility, independent availability and proposal-only behaviour."""
from itertools import combinations
from types import SimpleNamespace

import networkx as nx
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import enumerate_archetypes
from poe2_engine.package_search import (
    _row, ascendancy_bundles, check_package, generate_package_blueprints,
    resolve_providers,
)
from poe2_engine.tree_optimizer import _asc_point_cost


def test_partial_search_can_complete_three_piece_chain_but_not_self_start():
    main = _row("main", "offense", ("primary_damage",), requires_mechanics=("charges",))
    middle = _row("producer", "utility", ("clear",), enables_mechanics=("charges",),
                  requires_mechanics=("hit",))
    independent = _row("opener", "utility", ("utility",), enables_mechanics=("hit",))
    loop = _row("loop", "utility", ("utility",), enables_mechanics=("hit",),
                requires_mechanics=("charges",))
    assert check_package([main], complete=False) == (True, "partial")
    assert check_package([main])[0] is False
    assert not list(resolve_providers([main], [middle, loop]))
    assert list(resolve_providers([main], [middle, loop, independent])) == [(main, middle, independent)]
    assert check_package([main, middle, loop], available={"hit"})[0]


def test_shared_resource_budget_is_global_and_multi_role_source_counted_once():
    rows = [_row(str(i), "utility", ("utility", "defence"), spirit_cost=40) for i in range(3)]
    assert all(check_package(pair, max_spirit=100)[0] for pair in combinations(rows, 2))
    assert check_package(rows, max_spirit=100) == (False, "exceeds_spirit_budget")
    assert check_package([rows[0], rows[0]]) == (False, "duplicate_source")
    assert check_package(rows[:1], max_spirit=40)[0]


@pytest.mark.parametrize("claim", [
    "shield_wall_multi_segment_shotgun", "frost_wall_explicit_crystal_destroyer", "absent_rule",
])
def test_rejected_claim_never_becomes_a_training_candidate(claim):
    row = _row("test", "offense", ("primary_damage",), (claim,))
    assert not check_package([row], complete=False)[0]
    assert not list(resolve_providers([row], []))
    verified = _row("test", "offense", ("primary_damage",), ("shield_wall_slam_shatter",))
    assert list(resolve_providers([verified], [])) == [(verified,)]


def test_ascendancy_paths_share_costs_respect_exclusion_and_point_limit():
    asc = SimpleNamespace(name="Fixture", start_node_id=1)
    graph = nx.Graph([(1, 2), (2, 3), (2, 4), (1, 5), (5, 6)])
    gd = SimpleNamespace(ascendancy_graphs={asc.name: graph}, nodes={
        1: {}, 2: {"isMultipleChoice": True},
        3: {"isMultipleChoiceOption": True, "name": "A", "stats": ["Life Leech"]},
        4: {"isMultipleChoiceOption": True, "name": "B", "stats": ["Block"]},
        5: {}, 6: {"isNotable": True, "name": "C", "stats": ["Movement Speed"]},
    })
    choices = {b.names: b for b in ascendancy_bundles(gd, asc, 3)}
    assert ("A", "B") not in choices
    assert choices["A", "C"].points == 3
    assert choices["A", "C"].roles == {"sustain", "utility"}
    assert all("C" not in b.names for b in ascendancy_bundles(gd, asc, 1))


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_granted_flask_skills_allow_empty_hand_but_not_a_mace(gd):
    from poe2_engine.verifier import _normalize_weapon_classes
    arms = [row for row in enumerate_archetypes(gd, all_skills=True) if "Concoction" in row[2].name]
    assert arms
    assert "None" in _normalize_weapon_classes("Unarmed")
    assert "None" not in _normalize_weapon_classes("One Hand Mace")
    proposals = generate_package_blueprints(gd, arms)
    assert {a[2].name for a in arms} == {bp["main_skill"] for bp in proposals}
    assert all("Brew Concoction" in bp["required_ascendancy_notables"] for bp in proposals)


def test_actual_proposals_are_reproducible_and_do_not_award_credit(gd):
    arms = enumerate_archetypes(gd, skill_filter="Shield Wall", all_skills=True)
    proposals = generate_package_blueprints(gd, arms)
    assert proposals == generate_package_blueprints(gd, reversed(arms))
    assert len(proposals) == len({b["id"] for b in proposals}) == 4
    assert len({b["ascendancy_name"] for b in proposals}) >= 2
    assert len({b["partner_skill"] for b in proposals}) >= 2
    for bp in proposals:
        assert bp["package_rule_ids"] == ["shield_wall_slam_shatter"]
        assert not {"fitness", "pob_verified", "dps_lift", "earned_config"}.intersection(bp)
        assert _asc_point_cost(gd, bp["required_ascendancy_node_ids"]) <= 8
    kitava = next(b for b in proposals if b["ascendancy_name"] == "Smith of Kitava")
    assert kitava["partner_skill"] == "Sunder"
    assert "Mana Leech" in kitava["suggested_sustain_supports"]
    assert "Vulnerability" in kitava["suggested_utilities"]


def test_strict_mode_has_no_manual_partners(gd):
    arms = enumerate_archetypes(gd, skill_filter="Comet", all_skills=True, one_button=True)
    rows = generate_package_blueprints(gd, arms, one_button=True, budget_name="endgame_ssf")
    assert rows
    for bp in rows:
        assert not bp["partner_skill"] and not bp["suggested_sustain_supports"]
        assert not bp.get("locked_uniques")
        assert "Elemental Weakness" not in bp["suggested_utilities"]
