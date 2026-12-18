"""Dependency search across equal-cost branches, independent of any named class."""
from copy import deepcopy
from types import SimpleNamespace as NS

import networkx as nx
import pytest

from poe2_engine import dependency_search as search
from poe2_engine.verifier import VerificationReport


def stats(dps=100, ehp=200, reasons=()):
    return VerificationReport(valid=not reasons, hard_violations=list(reasons),
                              xml_roundtrip_checked=True, xml_roundtrip_ok=True,
                              witnessed_effective_dps=dps, total_ehp=ehp)


@pytest.fixture
def setup():
    graph = nx.Graph([(0, 1), (1, 2), (2, 10), (0, 3), (3, 4), (0, 5), (5, 6), (5, 7)])
    nodes = {i: {"name": "Node " + str(i)} for i in graph}
    nodes[0]["isAscendancyStart"] = True
    nodes[2].update(isMultipleChoiceVariant=True, isNotable=True,
                    variantOptions=[{"effectId": 20, "name": "A"}, {"effectId": 21, "name": "B"}])
    nodes[4].update(isMultipleChoiceVariant=True, isNotable=True,
                    variantOptions=[{"effectId": 40, "name": "C"}])
    nodes[5]["isMultipleChoice"] = True
    nodes[6]["isMultipleChoiceOption"] = nodes[7]["isMultipleChoiceOption"] = True
    nodes[10]["variantRequirement"] = {"nodeId": 2, "effectId": 20}
    gd = NS(nodes=nodes, ascendancy_graphs={"Test": graph}, find_gem=lambda g: g,
            gem_has_skill_type=lambda g, t: t == "HasReservation" and g == "Buff")
    spec = dict(nodes=[1, 2, 5, 6, 70], attributeChoices={"2": 20, "70": 1}, mainSocketGroup=1,
                config={"enemyIsBoss": "Pinnacle", "conditionEnemyFrozen": True},
                skills=[dict(label=k, gems=[dict(name=k)]) for k in ("Main", "Buff")])
    return gd, spec


def test_equal_cost_branch_and_effect_change(setup):
    gd, spec = setup
    original = deepcopy(spec)
    changes = list(search.variant_trials(gd, "Test", spec, set()))
    assert [(a, b) for a, b, _ in changes] == [(2, 2), (2, 4)]
    assert changes[0][2]["attributeChoices"] == {"2": 21, "70": 1}
    assert changes[1][2]["attributeChoices"] == {"4": 40, "70": 1}
    assert set(changes[1][2]["nodes"]) == {3, 4, 5, 6, 70}
    assert not list(search.variant_trials(gd, "Test", spec, {"node 2"}))
    assert not list(search.variant_trials(gd, "Test", dict(spec, nodes=spec["nodes"]+[10]), set()))
    assert not list(search.variant_trials(gd, "Test", dict(spec, weaponSets={"2": 1}), set()))
    assert spec == original


def test_mastery_with_two_dependent_edits(monkeypatch, setup):
    gd, spec = setup

    def verify(worker, data, trial, gem, **kwargs):
        assert trial["config"] == {"enemyIsBoss": "Pinnacle"}
        needs_spirit = 7 in trial["nodes"] and len(trial["skills"]) == 2
        if needs_spirit:
            return stats(reasons=["negative_spirit_unreserved:-5"])
        return stats(dps=120 if 7 in trial["nodes"] else 100,
                     ehp=(240 if 4 in trial["nodes"] else 200) - 30 * (7 in trial["nodes"]))

    monkeypatch.setattr(search, "verify_build_spec", verify)
    log = {}
    winner = search.optimise_choices(None, gd, spec, None, None, "Test", stats(), {"Buff"}, log)
    assert winner.report.witnessed_effective_dps == 120 and winner.report.total_ehp == 210
    assert winner.removed == "Buff"
    assert set(winner.spec["nodes"]) == {3, 4, 5, 7, 70}
    assert winner.spec["attributeChoices"] == {"4": 40, "70": 1}
    assert log["attempts"][-1]["status"] == "selected" and "defence" in log["attempts"][-1]


def test_same_damage_more_defence_wins_without_costing_extra_points(setup, monkeypatch):
    gd, spec = setup
    monkeypatch.setattr(search, "verify_build_spec", lambda w, g, s, *a, **kw: stats(ehp=200 + 10 * (4 in s["nodes"])))
    change = search.optimise_choices(None, gd, spec, None, None, "Test", stats(), set(), {})
    assert change.new == 4
    gd.nodes[3]["isFreeAllocate"] = True
    assert not search.optimise_choices(None, gd, spec, None, None, "Test", stats(), set(), {})


def test_installed_grant_protects_the_active_choice(setup):
    gd, spec = setup
    gd.nodes[2]["variantOptions"][0]["stats"] = ["Grants Skill: Main"]
    assert not list(search.variant_trials(gd, "Test", spec, set()))


def test_replacement_must_still_fund_an_existing_charge_cycle(monkeypatch, setup):
    gd, spec = setup
    base = stats()
    base.charge_payment = {"period": 2.0}
    monkeypatch.setattr(search, "verify_build_spec", lambda *a, **k: stats(dps=300))
    log = {}
    assert not search.optimise_choices(None, gd, spec, None, None, "Test", base, set(), log)
    assert all("missing_charge_payment" in row["reasons"] for row in log["attempts"])
