"""Retaining same-seed alternatives must respect the verifier and the search budget."""
import json

import pytest

from poe2_engine import trainer


def result(name, dps, ehp, fitness, verified=True, stress=True, displaced=()):
    return dict(
        _displaced_slots=list(displaced),
        entry=dict(verified=verified, verification_violations=[] if verified else ["budget_exceeded"],
                   playstyle="hardcore", hc_stress_passed=stress, estimated_divines=42,
                   supports=[name], total_ehp=ehp, fitness=fitness, effective_dps=999999),
        discovery=dict(screens=[dict(refresh_payment=dict(result="no_wait"))],
                       selection=dict(final_uniques=[], witnessed_dps=dps)),
        audit_spec=dict(links=[name]),
    )


@pytest.mark.parametrize("other,winner,reason", [
    (result("reserve", 105, 11, 40), "reserve", "dominates"),
    (result("reserve", 100, 9, 60), "refresh", "dominates"),
    (result("reserve", 105, 9, 60), "reserve", "fitness"),
    (result("reserve", 105, 11, 60, verified=False), "refresh", "verified"),
    (result("reserve", 105, 11, 60, stress=False), "refresh", "stress_ok"),
    (result("reserve", 0, 100, 60), "refresh", "paid_damage"),
    (result("reserve", 100, 10, 50), "refresh", "tie"),
])
def test_complete_searches(monkeypatch, other, winner, reason):
    calls = []
    task = dict(discovery_trace=True, dependency_search=True, seed=7, max_divines_override=50)

    def run(worker, gd, options, *, refresh_links=None):
        reserve_mana = refresh_links is not None
        assert task == options
        calls.append(reserve_mana)
        return other if reserve_mana else result("refresh", 100, 10, 50)

    monkeypatch.setattr(trainer, "_run_loadout", run)
    selected = trainer._execute_episode_core(None, None, task)
    assert calls == [False, True]
    assert "_displaced_slots" not in selected
    trace = json.loads(json.dumps(selected))["discovery"]["refresh_comparison"]
    assert trace["winner"] == winner and trace["reason"] == reason
    assert selected["audit_spec"]["links"] == [winner]
    assert trace["rejected_spec"]["links"] != [winner]
    assert trace["refresh"]["paid_dps"] == 100
    assert trace["reserve"]["ehp"] == other["entry"]["total_ehp"]


@pytest.mark.parametrize("trace,search,funded", [(False, True, True), (True, False, True), (True, True, False)])
def test_no_extra_work_for_controls_or_unfunded_episodes(monkeypatch, trace, search, funded):
    first = result("ordinary", 100, 10, 50)
    if not funded:
        first["discovery"]["screens"] = [{}]
    monkeypatch.setattr(trainer, "_run_loadout", lambda *args: first)
    task = dict(discovery_trace=trace, dependency_search=search)
    assert trainer._execute_episode_core(None, None, task) is first


def test_slot_search_shares_the_extra_arm_limit(monkeypatch):
    calls = []

    def run(worker, gd, options, *, preserve_slots=False):
        calls.append(preserve_slots)
        return result("ordinary", 100, 10, 50, displaced=[] if preserve_slots else ["Gloves"])

    monkeypatch.setattr(trainer, "_run_loadout", run)
    task = dict(discovery_trace=True, dependency_search=True)
    selected = trainer._execute_episode_core(None, None, task)
    assert calls == [False, True]
    assert selected["discovery"]["refresh_comparison"] == dict(reason="slot_comparison", winner=None)


@pytest.mark.parametrize("paid,defence,valid,changed_lineage,expected", [
    (101, 10, True, False, "selected"),
    (101, 9, True, False, "no_dominance"),
    (100, 11, True, False, "no_dominance"),
    (101, 10, False, False, "invalid"),
    (101, 10, True, True, "different_paid_links"),
])
def test_restore_only_verified_damage_gains(monkeypatch, paid, defence, valid, changed_lineage, expected):
    from types import SimpleNamespace

    from poe2_engine import verifier
    from poe2_engine.refresh_search import restore_damage_links

    gd = SimpleNamespace(find_gem=lambda name: SimpleNamespace(
        name=name, is_support=True, is_lineage=changed_lineage and name == "damage"))
    base = SimpleNamespace(witnessed_effective_dps=100, total_ehp=10)
    contender = SimpleNamespace(witnessed_effective_dps=paid, total_ehp=defence, valid=valid,
                                xml_roundtrip_checked=True, xml_roundtrip_ok=valid, hard_violations=[])
    monkeypatch.setattr(verifier, "verify_build_spec", lambda *args, **kwargs: contender)
    first = [dict(name="spell", level=12), dict(name="mana")]
    donor = [dict(name="spell", level=20), dict(name="damage")]
    spec = dict(skills=[dict(gems=first)])
    log = {}
    trial = restore_damage_links(None, gd, spec, None, None, False, base, donor, log)
    assert log["refresh_links"]["status"] == expected
    assert spec["skills"][0]["gems"][1]["name"] == "mana"
    if expected == "selected":
        assert trial[0]["skills"][0]["gems"] == [first[0], donor[1]]
    else:
        assert trial is None
