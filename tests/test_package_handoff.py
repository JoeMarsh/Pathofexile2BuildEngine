"""Offline controls for cache provenance and transmission of live concept requirements."""
import json
from types import SimpleNamespace

import networkx as nx
import pytest

from poe2_engine import mechanism_engine as mech


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    from poe2_engine import config

    monkeypatch.setattr(config, "POB_SRC", tmp_path)
    gd = SimpleNamespace(tree_version="1_0", gems_by_name={"Shield Wall": object()},
                         gem_consumes_freeze=lambda *_: False)
    economy = SimpleNamespace(to_dict=lambda: {"price": 6})
    seed = dict(id="proposal", label="Probe", main_skill="Shield Wall", ascendancy_name="Smith of Kitava",
                partner_skill="Sunder", package_score=100, pob_verified=True)
    payload = dict(schema_version=2, tree_version=gd.tree_version,
                   inputs=mech.mechanism_inputs(tmp_path, economy), composed_seeds=[seed])
    return gd, economy, payload


def test_load_provenance(tmp_path, inputs):
    gd, econ, payload = inputs
    audit = {}
    f = tmp_path / mech.MECHANISMS_V2_FILENAME

    def load():
        return mech.load_or_discover_mechanism_seeds(gd, econ, cache_dir=tmp_path, audit=audit)

    assert load() == [] and audit["status"] == "missing"
    f.write_text("broken")
    assert load() == [] and audit["status"] == "invalid"
    f.write_text(json.dumps(dict(payload, composed_seeds=[])))
    assert load() == [] and audit["status"] == "empty"
    f.write_text(json.dumps(payload))
    assert load()[0].partner_skill == "Sunder" and audit["status"] == "loaded"
    (tmp_path / "gems.json").write_text("{}")
    assert not load() and audit["status"] == "stale" and audit["mismatch"] == ["game"]
    (tmp_path / "calc.lua").write_text("return 42")
    assert not load() and "preview" in audit["mismatch"]


def test_feedback_without_cache(tmp_path, inputs):
    gd, econ, payload = inputs
    feedback = tmp_path / mech.VERIFIER_FEEDBACK_V2_FILENAME
    seed = payload["composed_seeds"][0]
    feedback.write_text(json.dumps(dict(harvested_seeds=[seed, seed, dict(seed, id="bad"), {}],
                                        blocked_seed_ids=["bad"])))
    audit = {}
    assert not mech.load_or_discover_mechanism_seeds(gd, econ, cache_dir=tmp_path)
    result, = mech.load_or_discover_mechanism_seeds(gd, econ, cache_dir=tmp_path, audit=audit)
    assert not result.pob_verified and result.package_score == 0
    assert audit["harvested"] == 4 and audit["filtered"] == 2 and audit["invalid"] == 1
    seed.update(locked_uniques=["Unique"], ssf_legal=False)
    feedback.write_text(json.dumps(dict(harvested_seeds=[seed])))
    assert not mech.load_or_discover_mechanism_seeds(gd, econ, cache_dir=tmp_path, audit=audit,
                                                      budget_name="endgame_ssf")


def test_package_permissions():
    def reasons(**kwargs):
        return mech.proposal_rejections(kwargs, "Shield Wall", "Smith of Kitava", False)

    assert not reasons(package_rule_ids=["shield_wall_slam_shatter"])
    assert reasons(package_rule_ids=["shield_wall_multi_segment_shotgun"])
    assert reasons(package_rule_ids=["unknown"])
    assert reasons(locked_partner_supports=["Mana Leech"])
    assert mech.proposal_rejections(dict(partner_skill="Sunder"), "Shield Wall", "Smith of Kitava", True)


def test_ascendancy_bundle():
    graph = nx.Graph([(0, 1), (1, 2), (1, 3), (0, 4)])
    asc = SimpleNamespace(name="Test", start_node_id=0)
    gd = SimpleNamespace(ascendancy_graphs={"Test": graph}, nodes={})
    assert mech.package_ascendancy_path(gd, asc, 3, [2, 3], [4]) == [1, 2, 3]
    assert mech.package_ascendancy_path(gd, asc, 2, [2, 3], [4]) is None
    assert mech.package_ascendancy_path(gd, asc, 3, [2, 3], [], 4) is None
    gd.nodes = {1: {"isMultipleChoice": True}, 2: {"isMultipleChoiceOption": True},
                3: {"isMultipleChoiceOption": True}}
    assert mech.package_ascendancy_path(gd, asc, 8, [2, 3], []) is None


def test_final_package_requires_actual_links_and_nodes():
    bp = dict(id="x", partner_skill="Sunder", locked_partner_supports=["Mana Leech"],
              required_ascendancy_notables=["A", "B"], required_ascendancy_node_ids=[1, 2])
    spec = dict(skills=[dict(gems=[dict(name="Shield Wall")]),
                        dict(gems=[dict(name="Sunder"), dict(name="Mana Leech")])], nodes=[1, 2])

    def outcome(partner="Sunder", valid=True):
        return mech.package_outcome(bp, spec, partner, valid, {"a", "b"}, set(), set(), "")

    assert outcome()["status"] == "accepted"
    assert outcome(valid=False)["status"] == "rejected"
    assert outcome("Stampede")["status"] == "descendant"
    spec["skills"][0]["gems"].append(spec["skills"][1]["gems"].pop())
    assert outcome()["reasons"] == ["locked_partner_supports_changed"]
    spec["nodes"].pop()
    assert "ascendancy_path_changed" in outcome()["reasons"]
