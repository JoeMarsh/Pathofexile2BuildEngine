"""Q1: missing, stale, false, hypothetical and failed evidence cannot qualify. Complete evidence still does."""

from __future__ import annotations

import json

import pytest

from poe2_engine.hc_requirements import assess
from poe2_engine.qualification import (
    EXPERIMENTAL, FAILED, QUALIFIED, UNKNOWN, QualificationReport, entry_evidence, is_official, partition,
)
from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive
from test_archive_integrity import _entry


def good(**extra):
    return _entry(**dict(dict(verified=True, verification_violations=[]), **extra))


def hc_stats(**changes):
    return dict(dict(life=4000, es=0, fireRes=75, coldRes=75, lightningRes=75, chaosRes=60, lifeRegen=0,
                     chaosMaxHit=12000, physMaxHit=10000, eleMaxHit=30000, dps=100000, ehp=40000,
                     oneShotDeaths=0, mapSurvivalPct=100, bossKillPct=100, hcStressPassed=True,
                     allHcScenariosPassed=True), **changes)


# --- entry evidence --------------------------------------------------------------------------


def test_complete_valid_entry_qualifies():
    ev = entry_evidence(good())
    assert ev.status == QUALIFIED and ev.reasons == () and is_official(good())


def test_constructor_and_legacy_rows_default_to_unknown_not_true():
    assert _entry().verified is None
    raw = good().to_dict()
    raw.pop("verified")
    legacy = ArchiveEntry.from_dict(raw)
    assert legacy.verified is None
    ev = entry_evidence(legacy)
    assert ev.status == UNKNOWN and ev.reasons == ("verification_not_recorded",)
    assert legacy.to_dict()["verified"] is None, "raw history is preserved, not rewritten as true or false"


@pytest.mark.parametrize("changes,status,reason", [
    (dict(verified=False), FAILED, "verification_failed"),
    (dict(verified=False, verification_violations=["x"]), FAILED, "verification_failed"),
    (dict(verification_violations=["illegal_support"]), FAILED, "unresolved_violations(1)"),
    (dict(verified=None), UNKNOWN, "verification_not_recorded"),
    (dict(verified=1), UNKNOWN, "verification_not_recorded"),
    (dict(verified="true"), UNKNOWN, "verification_not_recorded"),
    (dict(verification_violations=None), UNKNOWN, "violations_not_recorded"),
    (dict(fitness=float("nan")), FAILED, "fitness_not_finite"),
    (dict(effective_dps=float("inf")), FAILED, "effective_dps_not_finite"),
    (dict(effective_dps=0.0), FAILED, "no_damage"),
    (dict(experimental_rules=["some_hypothesis"]), EXPERIMENTAL, "experimental_rules:some_hypothesis"),
    (dict(experimental_fitness=999.0), EXPERIMENTAL, "experimental_rules:"),
])
def test_incomplete_false_or_hypothetical_evidence_never_qualifies(changes, status, reason):
    ev = entry_evidence(good(**changes))
    assert ev.status == status and reason in ev.reasons and not ev.qualified


@pytest.mark.parametrize("changes,status,reason", [
    (dict(playstyle="hardcore", hc_stress_passed=True), QUALIFIED, None),
    (dict(playstyle="hardcore", hc_stress_passed=False), FAILED, "hc_stress_failed_or_not_run"),
    (dict(playstyle="hardcore", hc_stress_passed=None), UNKNOWN, "hc_stress_not_recorded"),
    (dict(playstyle="softcore", hc_stress_passed=True), UNKNOWN, "evaluated_for_softcore_not_hardcore"),
])
def test_hardcore_role_needs_its_own_stress_evidence(changes, status, reason):
    ev = entry_evidence(good(**changes), role="hardcore")
    assert ev.status == status
    if reason:
        assert reason in ev.reasons
    assert entry_evidence(good(**changes), role="softcore").status == QUALIFIED


def test_counts_reconcile_by_role_and_keep_every_exclusion():
    rows = {
        "ok": good(), "legacy": good(verified=None), "false": good(verified=False),
        "viol": good(verification_violations=["v"]), "hyp": good(experimental_rules=["r"]),
    }
    report = QualificationReport()
    kept, _ = partition(rows.items(), role="softcore", report=report)
    hc, _ = partition({"hc_ok": good(playstyle="hardcore", hc_stress_passed=True),
                       "hc_bad": good(playstyle="hardcore")}.items(), role="hardcore", report=report)
    assert list(kept) == ["ok"] and list(hc) == ["hc_ok"]
    summary = report.summary()
    assert summary["softcore"] == {
        "considered": 5, "qualified": 1, "excluded": 4,
        "by_status": {"experimental": 1, "failed": 2, "qualified": 1, "unknown": 1},
        "exclusion_reasons": {"experimental_rules": 1, "unresolved_violations": 1, "verification_failed": 1,
                              "verification_not_recorded": 1},
    }
    assert summary["hardcore"]["considered"] == 2 and summary["hardcore"]["qualified"] == 1
    assert {r["key"] for r in report.exclusions()} == {"legacy", "false", "viol", "hyp", "hc_bad"}
    assert all(r["reasons"] for r in report.exclusions())


def test_evidence_stays_with_its_entry_through_sort_and_dedup():
    a, b = good(fitness=10.0), good(fitness=99.0, verified=None)
    ranked = sorted([("a", a), ("b", b)], key=lambda kv: -kv[1].fitness)
    kept, report = partition(ranked, role="softcore")
    assert list(kept) == ["a"], "the higher score cannot borrow the other entry's verification"
    assert report.exclusions()[0]["key"] == "b"


# --- archive admission -----------------------------------------------------------------------


def test_archive_rejects_unknown_and_false_even_with_empty_violations(tmp_path):
    arch = MAPElitesArchive(path=tmp_path / "a.json")
    for bad in (good(verified=None), good(verified=False), good(verified=False, verification_violations=["x"]),
                good(verification_violations=["x"])):
        assert arch.record(bad) == (False, False)
    assert not arch.archetypes and not arch.cells and arch.total_episodes == 4
    assert arch.record(good()) == (True, True)
    assert len(arch.archetypes) == 1


def test_unverified_incumbent_is_replaced_and_verified_incumbent_is_not_displaced_by_unknown(tmp_path):
    arch = MAPElitesArchive(path=tmp_path / "a.json")
    legacy = good(fitness=500.0, verified=None)
    arch.archetypes[legacy.archetype_key] = legacy  # as loaded from an old file
    assert arch.record(good(fitness=10.0))[1] is True
    assert arch.archetypes[legacy.archetype_key].fitness == 10.0
    assert arch.record(good(fitness=900.0, verified=None)) == (False, False)
    assert arch.archetypes[legacy.archetype_key].fitness == 10.0


def test_malformed_flags_make_the_archive_corrupt(tmp_path):
    for field, value in (("verified", "yes"), ("certified", None), ("hc_stress_passed", 1),
                         ("verification_violations", "none")):
        raw = good().to_dict()
        raw[field] = value
        p = tmp_path / f"{field}.json"
        p.write_text(json.dumps({"archetypes": {"k": raw}}), "utf-8")
        assert MAPElitesArchive(path=p).load_error is not None, field


def test_legacy_archive_loads_with_history_intact_and_nothing_qualifies(tmp_path):
    raw = good().to_dict()
    raw.pop("verified")
    p = tmp_path / "legacy.json"
    p.write_text(json.dumps({"archetypes": {f"k{i}": dict(raw, archetype_key=f"k{i}") for i in range(5)}}), "utf-8")
    arch = MAPElitesArchive(path=p)
    assert arch.load_error is None and len(arch.archetypes) == 5
    kept, report = partition(arch.archetypes.items(), role="softcore")
    assert kept == {} and report.summary()["softcore"]["by_status"] == {"unknown": 5}


# --- hardcore requirements -------------------------------------------------------------------


def test_complete_hc_evidence_passes():
    assert assess(hc_stats()) == (True, [], [])


@pytest.mark.parametrize("key", [
    "hcStressPassed", "allHcScenariosPassed", "fireRes", "coldRes", "lightningRes", "chaosRes", "chaosMaxHit",
    "physMaxHit", "eleMaxHit", "ehp", "dps", "oneShotDeaths", "mapSurvivalPct", "bossKillPct", "life", "es",
])
def test_each_missing_mandatory_hc_check_withholds_eligibility(key):
    stats = hc_stats()
    stats.pop(key)
    ok, failed, missing = assess(stats)
    assert not ok and missing and not failed


def test_empty_and_malformed_hc_stats_do_not_pass():
    assert not assess({})[0]
    assert not assess(dict(mapSurvivalPct=100, bossKillPct=100, ehp=42000, physMaxHit=8000, eleMaxHit=25000,
                           dps=200000, chaosRes=75))[0], "the review's absent-flag control"
    assert not assess(hc_stats(fireRes="capped"))[0]
    assert not assess(hc_stats(physMaxHit=float("nan")))[0]
    assert not assess(hc_stats(hcStressPassed="yes"))[0]
    assert not assess(hc_stats(allHcScenariosPassed=1))[0]


@pytest.mark.parametrize("changes", [
    dict(hcStressPassed=False), dict(allHcScenariosPassed=False), dict(fireRes=74), dict(physMaxHit=6249),
    dict(eleMaxHit=17499), dict(oneShotDeaths=1), dict(mapSurvivalPct=99.9), dict(chaosMaxHit=11999),
])
def test_each_failed_hc_check_fails(changes):
    ok, failed, _ = assess(hc_stats(**changes))
    assert not ok and failed


def test_certification_cannot_waive_stress_scenarios_or_max_hits():
    assert assess(hc_stats(hcCertified=True, ehp=10, dps=10))[0]
    for changes in (dict(hcStressPassed=False), dict(allHcScenariosPassed=False), dict(physMaxHit=6000),
                    dict(eleMaxHit=17000)):
        assert not assess(hc_stats(hcCertified=True, **changes))[0]
    for key in ("physMaxHit", "eleMaxHit", "hcStressPassed", "allHcScenariosPassed"):
        stats = hc_stats(hcCertified=True)
        stats.pop(key)
        assert not assess(stats)[0], key


def test_fallback_cannot_supply_flags_and_starter_stage_needs_recorded_results():
    stats = hc_stats()
    stats.pop("hcStressPassed")
    assert not assess(stats, fallback_stats={"hcStressPassed": True})[0]
    assert not assess({}, stage="starter")[0] and not assess({"viable": True}, stage="mid_game")[0]
