from copy import deepcopy
from types import SimpleNamespace as NS

import networkx as nx

from poe2_engine.tree_recovery import repair_tree, tree_issues, weapon_requirement_issues


def fixture():
    graph = nx.Graph([(0, 1), (1, 2), (2, 3), (3, 4), (2, 5), (4, 6), (6, 7)])
    nodes = {n: {} for n in graph}
    nodes[1] = {"isAttribute": True}
    nodes[4] = {"isKeystone": True, "stats": ["You can wield Two-Handed Clubs in one hand"]}
    gd = NS(nodes=nodes, constants={}, bases_by_type={"Two Hand Club": [{"name": "Hammer"}]},
            find_class=lambda n: NS(ascendancies=[], start_node_id=0), main_graph_for=lambda *args: graph)
    spec = dict(level=20, classId=1, nodes=[1, 3, 5], attributeChoices={"1": 1},
                items=[dict(slot="Weapon 1", raw="Rarity: NORMAL\nHammer"),
                       dict(slot="Weapon 2", raw="Rarity: NORMAL\nShield")],
                skills=[dict(gems=[dict(name="Main")])], weaponSets={"5": 2})
    return gd, spec


class Worker:
    def evaluate_spec(self, candidate):
        moved = candidate["attributeChoices"]["1"] == 3
        st = NS(str_val=10 if moved else 15, dex_val=10, int_val=10 if moved else 5,
                req_str=10, req_dex=10, req_int=10, spirit_unreserved=0, disabled_item_slots=[])
        return NS(ok=True, active_weapon_set=1, stats=st)


def test_reconnect_protected_gear_and_repair_deficit_together():
    gd, spec = fixture()
    untouched = deepcopy(spec)
    assert weapon_requirement_issues(gd, spec) == ["missing_weapon_permission:set1"]
    assert "stranded_passives:set0" in tree_issues(gd, spec)
    result = repair_tree(Worker(), gd, spec)
    assert result.spec and not tree_issues(gd, result.spec)
    assert set(result.spec["nodes"]) == {1, 2, 3, 4, 5}
    assert result.spec["attributeChoices"] == {"1": 3}
    assert spec == untouched
    result.spec["weaponSets"]["4"] = 2
    assert weapon_requirement_issues(gd, result.spec)


def test_no_excess_passives_or_forbidden_enabler():
    gd, spec = fixture()
    assert repair_tree(Worker(), gd, spec, max_passives=4).error.startswith("passive_budget")
    assert repair_tree(Worker(), gd, spec, blocked=[4]).error == "weapon_permission_unavailable"
    assert repair_tree(Worker(), gd, spec, blocked=[2]).error == "unreachable_passives"
    spec["items"].pop()
    assert not weapon_requirement_issues(gd, spec)
    assert not repair_tree(Worker(), gd, spec, blocked=[4]).error


def test_no_false_positive_for_other_bases_or_one_handed_exception():
    gd, spec = fixture()
    spec["items"][0]["raw"] += "\nCan be wielded in one hand"
    assert not weapon_requirement_issues(gd, spec)
    spec["items"][0]["raw"] = "Rarity: NORMAL\nBow"
    assert not weapon_requirement_issues(gd, spec)


def test_granted_points_are_separate_from_conversions_and_are_never_counted_twice():
    from poe2_engine.tree_optimizer import ascendancy_point_bonuses
    gd, spec = fixture()
    gd.nodes.update({
        20: dict(ascendancyName="Test", stats=["Grants 1 Passive Skill Point"]),
        21: dict(ascendancyName="Test", stats=["6 Passive Skill Points become Weapon Set Skill Points"]),
        22: dict(ascendancyName="Test", stats=["Grants 4 Passive Skill Points"] * 2,
                 variantOptions=[dict(effectId=n, stats=[f"Grants {n} Passive Skill Points"]) for n in (2, 4)]),
    })
    assert ascendancy_point_bonuses(gd, [20, 21, 22, 20]) == (3, 6)
    assert ascendancy_point_bonuses(gd, [20, 21, 22], {"22": 4}) == (5, 6)
    spec.update(nodes=[1, 2, 3, 4, 5, 20, 21], level=5)
    gd.constants.update(campaignQuestPassives=0, maxWeaponSetPoints=0)
    assert not tree_issues(gd, spec)
    assert "passive_budget:set2" in tree_issues(gd, spec, max_passives=4)
    spec["nodes"].remove(20)
    assert "passive_budget:set2" in tree_issues(gd, spec)
    spec["nodes"].remove(21)
    assert "weapon_set_budget:set2" in tree_issues(gd, spec)


def test_path_exchange_respects_locks_and_maximum_distance():
    from poe2_engine.tree_recovery import exchange_path
    gd, spec = fixture()
    spec.update(nodes=[1, 2, 3, 4, 5], weaponSets={})
    for node in gd.nodes.values():
        node.setdefault("isNotable", False)
    assert exchange_path(gd, spec, 7, max_hops=1) is None
    assert exchange_path(gd, spec, 7, locked=[3, 5], max_passives=6) is None
    trial, add, removed = exchange_path(gd, spec, 7, locked=[3], max_passives=6)
    assert add == [6, 7] and removed == [5]
    assert not tree_issues(gd, trial, max_passives=6)


def test_nearby_socket_paths_exclude_bound_or_ascendancy_sockets():
    from poe2_engine.jewel_search import nearby_sockets
    gd, spec = fixture()
    spec.update(nodes=[1, 2, 3, 4, 5], weaponSets={"5": 2})
    for n in (5, 6, 7):
        gd.nodes[n]["isJewelSocket"] = True
    gd.nodes[7]["ascendancyName"] = "Test"
    [(target, (trial, add, removed))] = nearby_sockets(gd, spec)
    assert target == 6 and add == [6] and not removed
    assert trial["weaponSets"] == {"5": 2} and 6 not in spec["nodes"]
    spec["weaponSets"]["4"] = 1
    assert not list(nearby_sockets(gd, spec))


def test_nearby_notable_requires_paid_verification_and_keeps_defensive_alternatives(monkeypatch):
    from poe2_engine.tree_recovery import challenge_nearby_notables
    gd, spec = fixture()
    gd.main_graph_for().add_edge(2, 8)
    gd.nodes[8] = dict(isNotable=True, name="Defensive")
    gd.nodes[6] = dict(isNotable=True, name="Offensive")
    spec.update(nodes=[1, 2, 3, 4, 5], weaponSets={})
    original = deepcopy(spec)

    def evaluate(trial):
        ev = Worker().evaluate_spec(trial)
        ev.stats.combined_dps = 150 if 6 in trial["nodes"] else 90
        ev.stats.total_ehp = 200 if 8 in trial["nodes"] else 100
        return ev

    def report(dps, payment):
        return NS(valid=True, xml_roundtrip_checked=True, xml_roundtrip_ok=True, charge_payment=payment,
                  witnessed_effective_dps=dps, total_ehp=100, witnessed_config={}, hard_violations=[],
                  dropped_slots=[], dropped_nodes=[], warnings=[])

    def verify(_, gd, trial, *args, **kwargs):
        return report(150, None) if 6 in trial["nodes"] else report(110, {"funded": True})

    monkeypatch.setattr("poe2_engine.verifier.verify_build_spec", verify)
    trace = []
    trial, chosen = challenge_nearby_notables(NS(evaluate_spec=evaluate), gd, spec, None, None,
                                               report(100, {"funded": True}), trace, limit=2)
    assert 8 in trial["nodes"] and chosen.witnessed_effective_dps == 110
    assert [x["status"] for x in trace] == ["unverified", "selected"]
    assert spec == original
    assert spec["nodes"] == [1, 2, 3, 4, 5]


def primary_fixture():
    gd, spec = fixture()
    graph = gd.main_graph_for()
    graph.add_edges_from([(6, 8), (8, 9), (2, 10), (2, 11), (2, 12)])
    for n in graph:
        gd.nodes.setdefault(n, {}).update(name=f"Node {n}", isNotable=False)
    gd.nodes[9].update(isNotable=True, stats=["15% increased Accuracy Rating", "+10 to Dexterity"])
    spec.update(nodes=[1, 2, 3, 4, 5, 6, 10, 11, 12], level=8,
                weaponSets={"6": 1, "10": 1, "11": 1, "5": 2, "12": 3})
    gd.constants.update(campaignQuestPassives=0, maxWeaponSetPoints=3)
    return gd, spec


def test_primary_path_replaces_only_primary_leaves_and_preserves_locks():
    from poe2_engine.tree_recovery import exchange_main_set_path, exchange_path
    gd, spec = primary_fixture()
    original = deepcopy(spec)
    assert not tree_issues(gd, spec)
    assert not exchange_path(gd, spec, 9)
    trial, added, removed = exchange_main_set_path(gd, spec, 9)
    assert added == [8, 9] and removed == [10, 11]
    assert trial["weaponSets"] == {"6": 1, "8": 1, "9": 1, "5": 2, "12": 3}
    assert not tree_issues(gd, trial)
    assert not exchange_main_set_path(gd, spec, 9, locked=[10])
    assert not exchange_main_set_path(gd, spec, 9, max_hops=1)
    assert not exchange_main_set_path(gd, spec, 9, max_passives=6)
    assert not exchange_main_set_path(gd, dict(spec, one_button=True), 9)
    assert not exchange_main_set_path(gd, dict(spec, activeWeaponSet=2), 9)
    assert spec == original


def test_primary_paths_never_steal_other_branches_or_traverse_global_passives():
    from poe2_engine.tree_recovery import exchange_main_set_path
    gd, spec = primary_fixture()
    for key in ("isJewelSocket", "containJewelSocket", "isKeystone", "isAttribute"):
        gd.nodes[8][key] = True
        assert not exchange_main_set_path(gd, spec, 9)
        gd.nodes[8].pop(key)
    gd.nodes[9]["stats"] = ["5% increased maximum Life"]
    assert not exchange_main_set_path(gd, spec, 9)
    gd.nodes[9]["stats"] = ["15% increased Attack Speed"]
    gd.nodes[10]["stats"] = ["+5 to Strength"]
    assert not exchange_main_set_path(gd, spec, 9)
    gd.nodes[10]["stats"] = []
    gd.nodes[5]["unlockConstraint"] = {"nodes": [11]}
    assert not exchange_main_set_path(gd, spec, 9)
    gd.nodes[5].pop("unlockConstraint")
    spec["weaponSets"]["6"] = 2
    assert not exchange_main_set_path(gd, spec, 9)


def test_nearby_search_reaches_notable_from_bound_anchor(monkeypatch):
    from poe2_engine.tree_recovery import challenge_nearby_notables
    gd, spec = primary_fixture()
    original = deepcopy(spec)

    def evaluate(trial):
        assert not tree_issues(gd, trial)
        assert all(trial["weaponSets"][str(n)] == 1 for n in (6, 8, 9))
        ev = Worker().evaluate_spec(trial)
        ev.stats.combined_dps = 110
        ev.stats.total_ehp = 100
        return ev

    report = NS(valid=True, xml_roundtrip_checked=True, xml_roundtrip_ok=True, charge_payment={"funded": True},
                witnessed_effective_dps=100, total_ehp=100, witnessed_config={}, hard_violations=[],
                dropped_slots=[], dropped_nodes=[], warnings=[])

    def verify(_, gd, trial, *args, **kwargs):
        assert kwargs["inspect_roundtrip_xml"] and not tree_issues(gd, trial)
        result = deepcopy(report)
        result.witnessed_effective_dps = 109
        return result

    monkeypatch.setattr("poe2_engine.verifier.verify_build_spec", verify)
    log = []
    trial, chosen = challenge_nearby_notables(NS(evaluate_spec=evaluate), gd, spec, None, None, report, log)
    assert log[0]["status"] == "selected" and log[0]["weapon_set"] == 1
    assert chosen.witnessed_effective_dps == 109 and 9 in trial["nodes"]
    assert spec == original
