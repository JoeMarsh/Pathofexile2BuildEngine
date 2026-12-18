from copy import deepcopy
from types import SimpleNamespace as NS

import networkx as nx
import pytest

from poe2_engine import variant_goal as goal
from poe2_engine.verifier import VerificationReport


@pytest.fixture
def setup():
    graph = nx.Graph([(0, 1), (1, 2), (0, 3), (3, 4), (4, 5)])
    nodes = {n: {"name": str(n)} for n in graph}
    nodes[0]["isAscendancyStart"] = True
    nodes[2]["variantOptions"] = [dict(name="First", effectId=20)]
    nodes[4]["variantOptions"] = [dict(name="Goal", effectId=40), dict(name="Other", effectId=41)]
    nodes[5]["variantRequirement"] = dict(nodeId=4, effectId=41)
    gd = NS(ascendancy_graphs={"Example": graph}, nodes=nodes, find_gem=lambda x: x)
    spec = dict(nodes=[1, 2, 100], attributeChoices={"2": 20, "100": 7},
                skills=[dict(gems=[dict(name="Primary")])])
    return gd, spec


def test_branch_refunds_only_the_two_required_points(setup):
    gd, s = setup
    gd.nodes[2]["variantOptions"][0]["stats"] = ["Grants Skill: Implicit"]
    gd.nodes[4]["variantOptions"][0]["stats"] = ["Grants Skill: Replacement"]
    gd.nodes[4]["variantOptions"][1]["stats"] = ["Grants Skill: Inactive"]
    original = deepcopy(s)
    log = {}
    trial, row = next(goal.goal_paths(gd, "Example", s, "Goal", 2, log))
    assert row["refund"] == [1, 2] and row["points_after"] == 2
    assert row["lost_skills"] == ["Implicit"]
    assert row["gained_skills"] == ["Replacement"]
    assert trial["nodes"] == [100, 3, 4]
    assert trial["attributeChoices"] == {"4": 40, "100": 7}
    assert s == original
    trial, row = next(goal.goal_paths(gd, "Example", s, "40", 4, {}))
    assert row["refund"] == [] and trial["nodes"] == [1, 2, 100, 3, 4]


def test_frozen_and_protected_nodes_explain_the_blocker(setup):
    gd, s = setup
    log = {}
    assert not list(goal.goal_paths(gd, "Example", s, "Goal", 2, log, freeze=True))
    assert log["refund_needed"] == 2 and log["attempts"] == []
    assert not list(goal.goal_paths(gd, "Example", s, "Goal", 2, {}, locked=[2]))
    gd.nodes[2]["variantOptions"][0]["stats"] = ["Grants Skill: Primary"]
    assert not list(goal.goal_paths(gd, "Example", s, "Goal", 2, {}))


def test_sibling_choice_cannot_invalidate_existing_dependency(setup):
    gd, s = setup
    s.update(nodes=[3, 4, 5], attributeChoices={"4": 41})
    log = {}
    assert not list(goal.goal_paths(gd, "Example", s, "Goal", 3, log))
    assert "requires_effect:5:4:41" in log["blockers"]
    s["nodes"].remove(5)
    assert not list(goal.goal_paths(gd, "Example", s, "Goal", 3, {}, locked=[4]))
    path, = goal.goal_paths(gd, "Example", s, "Goal", 3, {}, freeze=True)
    assert path[0]["attributeChoices"]["4"] == 40


def test_missing_and_ambiguous_names_fail_without_proposing_other_effects(setup):
    gd, s = setup
    for target, error in (("Absent", "unknown_effect"), ("Goal", "ambiguous_effect:use_effect_id")):
        gd.nodes[2]["variantOptions"][0]["name"] = "Goal"
        log = {}
        assert not list(goal.goal_paths(gd, "Example", s, target, 2, log))
        assert log["blockers"] == [error] and not log["attempts"]


@pytest.mark.parametrize("effect,paid,expected", [(40, True, "verified"), (41, True, "blocked"),
                                                   (40, False, "blocked")])
def test_legality_is_independent_of_score_but_checks_payment_and_actual_import(
        setup, monkeypatch, effect, paid, expected):
    gd, s = setup
    s["requireIndependentCharges"] = True
    source = dict(audit_spec=s, entry=dict(ascendancy_name="Example", main_skill="Primary",
                                          effective_dps=100, total_ehp=100))
    seen = []
    def verify(worker, data, trial, gem, **kwargs):
        seen.append(trial["attributeChoices"]["4"])
        return VerificationReport(valid=True, witnessed_effective_dps=1, total_ehp=1,
                                  charge_payment={"period": 1} if paid else {},
                                  xml_roundtrip_checked=True, xml_roundtrip_ok=True)
    monkeypatch.setattr(goal, "verify_build_spec", verify)
    monkeypatch.setattr(goal, "tree_issues", lambda *_: [])
    worker = NS(evaluate_spec=lambda _: NS(ok=True, pob_xml="xml"),
                inspect_xml=lambda _: dict(ok=True, inspection=dict(allocatedVariants={"4": effect})))
    result = goal.prove_goal(worker, gd, source, "Goal", NS(ascendancy_points=2))
    assert result.trace["status"] == expected
    assert bool(result.xml) == (expected == "verified")
    assert seen == [40]
    assert s["attributeChoices"] == {"2": 20, "100": 7}
