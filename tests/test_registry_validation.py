"""M3: strict registry validation. Uses the review's control labels (`registry_controls.py`) so the
before and after can be compared row by row."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from poe2_engine import mechanic_primitives as mp
from poe2_engine import official_credit, registry_validation as rv
from poe2_engine.combat_mechanics import training_verified

ROOT = Path(__file__).resolve().parents[1]
RAW = json.loads(mp.DEFAULT_INTERACTIONS_PATH.read_text(encoding="utf-8"))
RID = "orb_of_storms_cast_trigger"


def _doc(edit, rid=RID):
    doc = copy.deepcopy(RAW)
    edit(next(r for r in doc["interactions"] if r["id"] == rid), doc)
    return doc


def _load(doc, tmp_path, monkeypatch=None):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    reg = mp.load_verified_interactions(path)
    if monkeypatch is not None:
        monkeypatch.setattr(mp, "_DEFAULT_REGISTRY_CACHE", reg)
    return reg


def test_original_registry_is_clean_and_every_verified_rule_can_be_enforced():
    found = rv.validate(RAW, root=ROOT)
    assert found.errors == [] and found.credit_blockers == {}
    reg = mp.load_verified_interactions()
    assert len(reg.verified()) == 30 and reg.credit_blocked() == []
    assert {r.id for r in reg.by_status("disproved")} == {
        "shield_wall_multi_segment_shotgun",
        "frost_wall_overkill_trampletoe_herald_of_ash",
    }
    assert all(r.evidence.get("patch") == reg.game_patch for r in reg.verified())


# --- malformed files are rejected at load ------------------------------------------------------

MALFORMED = {
    "missing status": (lambda row, doc: row.pop("status"), "status is required"),
    "misspelled status": (lambda row, doc: row.update(status="typo"), "unsupported status"),
    "duplicate ID": (lambda row, doc: doc["interactions"].append(copy.deepcopy(row)), "duplicate ID"),
    "negative overlap": (lambda row, doc: row["pricing_constraints"].update(max_overlapping_explosions_per_target=-4),
                         "non-negative integer"),
    "zero spacing": (lambda row, doc: row["pricing_constraints"].update(default_segment_spacing_m=0), "must be positive"),
    "unknown mode": (lambda row, doc: row["pricing_constraints"].update(interaction_mode="made_up"), "interaction_mode"),
    "unknown rule field": (lambda row, doc: row.update(credit="yes"), "unsupported field 'credit'"),
    "unknown part field": (lambda row, doc: row["parts"]["interval_bolts"].update(multiplier=2), "unsupported field"),
    "part without state": (lambda row, doc: row["parts"]["interval_bolts"].pop("state"), "state is required"),
    "supported part without evidence": (lambda row, doc: row["parts"]["interval_bolts"].pop("evidence"),
                                        "supported part needs evidence"),
    "inverted range": (lambda row, doc: row["parts"]["interval_bolts"].update(range=[5, 1], unit="events"),
                       "low <= high"),
    "range without unit": (lambda row, doc: row["parts"]["interval_bolts"].update(range=[1, 5]), "needs a unit"),
    "part cycle": (lambda row, doc: (row["parts"]["cast_trigger_frequency"].update(depends_on=["realised_benefit"]),
                                     row["parts"]["realised_benefit"].update(depends_on=["cast_trigger_frequency"])),
                   "dependency cycle between parts"),
    "supported on unresolved": (lambda row, doc: row["parts"]["interval_bolts"].update(depends_on=["realised_benefit"]),
                                "supported but depends on"),
    "wrong evidence namespace": (lambda row, doc: row["parts"]["bolt_values"]["evidence"][0].update(namespace="preview"),
                                 "belongs to namespace 'client'"),
    "unknown evidence kind": (lambda row, doc: row["parts"]["bolt_values"]["evidence"][0].update(kind="vibes"),
                              "supported kind"),
    "rule dependency cycle": (lambda row, doc: (
        row["coverage"].update(depends_on=["tempest_bell_strike_shockwave"]),
        next(r for r in doc["interactions"] if r["id"] == "tempest_bell_strike_shockwave")["coverage"].update(
            depends_on=[RID])), "dependency cycle between rules"),
    "unknown rule dependency": (lambda row, doc: row["coverage"].update(depends_on=["nope"]), "unknown rule"),
    "hypothesis without question": (lambda row, doc: row.update(status="unverified_hypothesis", verification_questions=[]),
                                    "needs a verification question"),
}


@pytest.mark.parametrize("label", sorted(MALFORMED))
def test_malformed_registry_is_rejected(label, tmp_path):
    edit, message = MALFORMED[label]
    doc = _doc(edit)
    assert any(message in e for e in rv.validate(doc).errors), rv.validate(doc).errors
    with pytest.raises(ValueError, match="strict validation"):
        _load(doc, tmp_path)


def test_named_tests_and_client_stats_are_checked_when_inputs_are_supplied():
    doc = _doc(lambda row, doc: row["parts"]["interval_bolts"].update(control="tests/not_a_real_file.py::test_fixture"))
    assert rv.validate(doc).errors == [], "skipped without a root, never assumed"
    assert any("does not exist" in e for e in rv.validate(doc, root=ROOT).errors)
    doc = _doc(lambda row, doc: row["evidence"].update(stat_ids=["does_not_exist"]))
    found = rv.validate(doc, client_stats={"orb_of_storms_base_bolt_frequency_ms"})
    assert "which is not a client stat ID" in found.credit_blockers[RID][0]
    assert RID not in rv.validate(doc).credit_blockers and "not checked" in rv.validate(doc).notes[RID][-1]


def test_every_cited_stat_of_a_verified_rule_resolves_in_the_client_index():
    db = Path(os.environ.get("POE2_GAME_INDEX") or ROOT / "build/game-index/game.sqlite")
    if not db.is_file():
        pytest.skip("local index needed")
    found = rv.validate(RAW, root=ROOT, client_stats=rv.client_stat_names(db))
    assert found.ok, found.to_dict()


# --- a verified rule with incomplete evidence earns nothing ------------------------------------

BLOCKED = {
    "no evidence": (lambda row, doc: row.pop("evidence"), "no evidence recorded"),
    "no patch": (lambda row, doc: row["evidence"].pop("patch"), "evidence has no patch"),
    "wrong patch": (lambda row, doc: row["evidence"].update(patch="other"), "evidence is for patch 'other'"),
    "stale part evidence": (lambda row, doc: row["parts"]["bolt_values"]["evidence"][0].update(patch="poe2_0.4"),
                            "client evidence is for patch"),
    "depends on hypothesis": (lambda row, doc: row["coverage"].update(depends_on=["comet_close_cast_control"]),
                              "depends on comet_close_cast_control"),
}


@pytest.mark.parametrize("label", sorted(BLOCKED))
def test_incomplete_verified_rule_keeps_its_status_but_loses_credit(label, tmp_path, monkeypatch):
    edit, message = BLOCKED[label]
    reg = _load(_doc(edit), tmp_path, monkeypatch)
    rule = reg.get(RID)
    assert rule.status == "verified" and any(message in b for b in rule.credit_blockers)
    assert rule.tier == 2 and not rule.is_verified and rule not in reg.verified()
    assert not rule.part_supported("interval_bolts")
    assert training_verified(RID) is False
    assert not official_credit.allowed(RID, "interval_bolts")
    other = reg.get("tempest_bell_strike_shockwave")
    assert other.is_verified and other.part_supported("shockwave_rate"), "one blocked rule does not affect another"


def test_a_caller_without_a_part_gets_no_credit_while_one_is_open(tmp_path, monkeypatch):
    """Older callers ask for the whole rule. Verifying a rule with an open part must not pay that part."""
    rid = "blade_vortex_herald_of_chayula_decay"
    assert training_verified(rid)
    reg = _load(_doc(lambda row, doc: row["parts"].update(
        pause=dict(row["parts"]["frequency"], state="unresolved", next="Find a film.")), rid), tmp_path, monkeypatch)
    assert reg.get(rid).is_verified and not training_verified(rid)


def test_scheduling_blocker_is_not_a_credit_blocker(tmp_path, monkeypatch):
    """`coverage.blocker` says when a review can happen. It neither grants nor removes credit."""
    reg = _load(_doc(lambda row, doc: row["coverage"].update(blocker="waiting for a recording session")),
                tmp_path, monkeypatch)
    assert reg.get(RID).credit_blockers == () and reg.get(RID).is_verified
    hyp = "blink_roll_availability"
    def closed(row, doc):
        row["coverage"]["systems"] = {s: {"state": "not_applicable", "note": "fixture"} for s in ("engine", "trainer")}
        row["coverage"].pop("blocker", None)
    reg = _load(_doc(closed, hyp), tmp_path, monkeypatch)
    assert reg.get(hyp).tier == 2 and not official_credit.allowed(hyp, "map_move_speed")


def test_hypothesis_and_disproved_fixtures_never_reach_training(tmp_path, monkeypatch):
    for status, tier in (("unverified_hypothesis", 2), ("disproved", 3)):
        level = "weak" if tier == 2 else "against"
        reg = _load(_doc(lambda row, doc: row.update(status=status, verification_questions=["Resolve?"],
                                                     validation={**row["validation"], "level": level})),
                    tmp_path, monkeypatch)
        assert reg.get(RID).tier == tier and training_verified(RID) is False


def test_migration_report_runs_and_lists_each_verified_rule(tmp_path):
    import subprocess
    import sys

    out = tmp_path / "report.json"
    done = subprocess.run([sys.executable, str(ROOT / "scripts/registry_migration.py"), "--out", str(out), "--strict",
                           "--db", str(tmp_path / "absent.sqlite")], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["client_index_checked"] is False and report["errors"] == []
    assert len(report["verified_rules"]) == 30 and all(r["safe_to_enforce"] for r in report["verified_rules"])
    undeclared = [r["id"] for r in report["verified_rules"] if not r["parts"]]
    assert undeclared == [], "every verified rule names its parts"


LOG = {"level": "strong", "checked": "2026-12-23", "patch": RAW["game_patch"], "sources": ["client row 1", "film A"],
       "checked_by": "a second auditor", "refutation": "Looked for a failing use, found none.",
       "score_effect": "none", "overturned_by": "A use that fails."}


def _logged(rule_status="verified", **change):
    log = {k: v for k, v in {**LOG, **change}.items() if v is not None}
    return rv.validate(_doc(lambda row, doc: row.update(status=rule_status, validation=log,
                                                        verification_questions=["Resolve?"])))


def test_evidence_level_decides_the_status():
    """A rule cannot say verified on weak evidence, nor stay open once the evidence speaks against it."""
    rate = {"value": .65, "unit": "share of uses", "basis": "lower end of 25 of 29"}
    fits = {"strong": "verified", "good": "verified", "weak": "unverified_hypothesis", "against": "disproved"}
    for level, right in fits.items():
        for status in rv.STATUSES:
            errors = _logged(status, level=level, rate=rate).errors
            assert (errors == []) == (status == right), (level, status, errors)


@pytest.mark.parametrize("change, part", [
    ({"level": "sure"}, "level must be one of"), ({"sources": ["film A", "film A"]}, "second, independent source"),
    ({"sources": []}, "must list what was checked"), ({"checked": "today"}, "must be a date"),
    ({"checked_by": None}, "checked_by is required"), ({"refutation": " "}, "refutation is required"),
    ({"overturned_by": None}, "overturned_by is required"), ({"score_effect": None}, "score_effect is required"),
    ({"level": "good"}, "cautious rate"), ({"rate": {"value": 0, "unit": "x", "basis": "y"}}, "positive value"),
    ({"credit": 1}, "unsupported field 'credit'"),
])
def test_incomplete_evidence_log_is_refused(change, part):
    assert any(part in e for e in _logged(**change).errors)


def test_a_new_patch_takes_credit_until_the_rule_is_checked_again(tmp_path, monkeypatch):
    rid = "blade_vortex_herald_of_chayula_decay"  # every part of it is supported
    log = dict(LOG, patch="poe2_0.9")
    reg = _load(_doc(lambda row, doc: row.update(validation=log), rid), tmp_path, monkeypatch)
    assert reg.get(rid).credit_blockers and not training_verified(rid)
    reg = _load(_doc(lambda row, doc: row.update(validation=LOG), rid), tmp_path, monkeypatch)
    assert reg.get(rid).validation["level"] == "strong" and training_verified(rid)


def test_a_log_alone_never_gives_credit(tmp_path, monkeypatch):
    """The open part of a verified rule stays unpaid, however good the log of the rule is."""
    rid = "blade_vortex_herald_of_chayula_decay"
    reg = _load(_doc(lambda row, doc: row.update(validation=LOG, parts=dict(row["parts"], pause=dict(
        row["parts"]["frequency"], state="unresolved", next="Find a film."))), rid), tmp_path, monkeypatch)
    assert reg.get(rid).is_verified and not training_verified(rid)


def test_parked_rules_say_what_brings_them_back():
    parked = {"effect": "0.4 points", "measured_on": "three best builds", "returns_when": "a patch changes it"}
    hyp = "blink_roll_availability"
    def errors(record, priority=3):
        return rv.validate(_doc(lambda row, doc: row["coverage"].update(parked=record, priority=priority), hyp)).errors
    assert errors(parked) == []
    assert any("can be parked" in e for e in errors(parked, 1))
    assert any("coverage.parked needs" in e for e in errors({"effect": "small"}))
