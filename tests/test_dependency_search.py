from copy import deepcopy
from types import SimpleNamespace as NS

import networkx as nx
import pytest

from poe2_engine import dependency_search as search
from poe2_engine.verifier import VerificationReport


def report(dps=100, ehp=200, reasons=(), checked=True):
    return VerificationReport(valid=not reasons, hard_violations=list(reasons),
                              xml_roundtrip_checked=checked, xml_roundtrip_ok=checked,
                              witnessed_effective_dps=dps, total_ehp=ehp)


@pytest.fixture
def fixture():
    # A synthetic tree with no class, gem or item from the Eviscerate pilot.
    gd = NS(nodes={1: dict(name="Parent", isMultipleChoice=True),
                   2: dict(name="Alpha", isMultipleChoiceOption=True),
                   3: dict(name="Beta", isMultipleChoiceOption=True),
                   4: dict(name="Wrong cost", isMultipleChoiceOption=True, isFreeAllocate=True),
                   5: dict(name="Other")},
            ascendancy_graphs={"Class": nx.Graph([(1, 2), (1, 3), (1, 4), (1, 5)])},
            find_gem=lambda name: name,
            gem_has_skill_type=lambda name, t: t == "HasReservation" and name != "Cast")
    spec = dict(nodes=[1, 2], mainSocketGroup=2,
                skills=[dict(label=k, gems=[dict(name=k)]) for k in ("Buff", "Main", "Cast", "Locked")])
    return gd, spec


def test_sibling_requires_active_parent_exclusivity_and_locks(fixture):
    gd, spec = fixture
    assert list(search.alternatives(gd, "Class", spec, set())) == [(2, 3)]
    assert not list(search.alternatives(gd, "Class", spec, {"alpha"}))
    assert not list(search.alternatives(gd, "Class", dict(spec, weaponSets={"2": 1}), set()))
    assert not list(search.alternatives(gd, "Class", dict(spec, nodes=[2]), set()))
    gd.nodes[3]["unlockConstraint"] = {"nodes": [5]}
    assert not list(search.alternatives(gd, "Class", spec, set()))


@pytest.mark.parametrize("repair,expected", [
    (report(120), "selected"), (report(90), "no_dps_gain"), (report(120, 180), "lower_ehp"),
    (report(120, checked=False), "rejected"), (report(200, reasons=["illegal_link"]), "rejected"),
])
def test_constraint_repair_and_roll_back(monkeypatch, fixture, repair, expected):
    gd, spec = fixture
    original = deepcopy(spec)
    log = {}

    def verify(worker, data, trial, gem, **kwargs):
        assert trial["nodes"] == [1, 3]
        assert kwargs["inspect_roundtrip_xml"]
        assert trial["skills"][trial["mainSocketGroup"] - 1]["label"] == "Main"
        if len(trial["skills"]) == 4:
            return report(1000, reasons=["negative_spirit_unreserved:-5"])
        assert [x["label"] for x in trial["skills"]] == ["Main", "Cast", "Locked"]
        return repair

    monkeypatch.setattr(search, "verify_build_spec", verify)
    change = search.optimise_choices(None, gd, spec, None, None, "Class", report(),
                                     {"Main", "Buff", "Cast"}, log)
    assert bool(change) == (expected == "selected")
    assert spec == original
    assert [a["status"] for a in log["attempts"]] == ["rejected", expected]
    assert log["attempts"][1]["parent"] == 0


def test_unrelated_failure_is_never_fixed_by_deleting_a_buff(monkeypatch, fixture):
    gd, spec = fixture
    log = {}
    monkeypatch.setattr(search, "verify_build_spec", lambda *a, **k: report(reasons=["illegal_link"]))
    assert not search.optimise_choices(None, gd, spec, None, None, "Class", report(), {"Buff"}, log)
    assert len(log["attempts"]) == 1
    assert not search.optimise_choices(None, gd, spec, None, None, "Class", report(), {"Buff"}, log, limit=0)
    assert log["truncated"] and not log["attempts"]


def test_late_choice_uses_new_links_and_only_earned_surplus(monkeypatch, fixture):
    gd, spec = fixture
    def verify(worker, data, trial, gem, **kwargs):
        assert len(trial["skills"]) == 4
        r = report(100 if len(trial["skills"][1]["gems"]) == 2 else 90)
        r.charge_payment = {"life_overflow": 20., "life_overflow_limit": 50.}
        return r

    monkeypatch.setattr(search, "verify_build_spec", verify)
    base = report()
    base.charge_payment = {"life_overflow": 0., "life_overflow_limit": 100.}
    assert not search.optimise_choices(None, gd, spec, None, None, "Class", base, set(), {})
    spec["skills"][1]["gems"].append({"name": "New Support"})
    result = search.optimise_choices(None, gd, spec, None, None, "Class", base, set(), {})
    assert result.new == 3 and result.spec["skills"] == spec["skills"]
    base.charge_payment["life_overflow"] = 20.
    assert not search.optimise_choices(None, gd, spec, None, None, "Class", base, set(), {})


def test_paid_second_copy_is_priced_and_must_preserve_defence_and_setup(monkeypatch):
    gd = NS(uniques_by_name={"Token": {"base": "Sword", "raw": "Token\nSword"}})
    held = dict(name="Token", base="Sword", slot="Weapon 2", divines=7)
    tier = NS(name="endgame", max_uniques=2, max_unique_divines=8)
    spec = dict(items=[dict(slot="Weapon 1", raw="Rarity: RARE\nBlade\nSword"),
                       dict(slot="Weapon 2", raw="Rarity: UNIQUE\nToken\nSword"),
                       dict(slot="Weapon 1 Swap", raw="Setup")], config={"conditionFullLife": True})
    base = report()
    base.charge_payment = {"period": 5}
    result = report(120)
    result.charge_payment = {"period": 2}
    monkeypatch.setattr("poe2_engine.uniques.format_unique_for_pob", lambda raw, **kwargs: "Rarity: UNIQUE\n"+raw)
    monkeypatch.setattr("poe2_engine.tree_recovery.weapon_requirement_issues", lambda *a: [])
    monkeypatch.setattr(search, "verify_build_spec", lambda *a, **k: result)
    def run(price):
        return search.complete_weapon_pair(None, gd, spec, NS(name="Test"), tier, base, [held], price, {})
    assert not run(6.9)
    trial, _, item = run(7)
    assert item == dict(held, slot="Weapon 1")
    assert trial["items"][0]["raw"] == trial["items"][1]["raw"]
    assert trial["items"][2]["raw"] == "Setup" and spec["items"][0]["raw"].startswith("Rarity: RARE")
    result.total_ehp -= 1
    assert not run(7)
    result.total_ehp += 1
    result.charge_payment = {}
    assert not run(7)
