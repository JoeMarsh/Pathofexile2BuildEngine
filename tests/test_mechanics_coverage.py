import csv
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

import mechanics_coverage as coverage
from poe2_engine.mechanic_primitives import VerifiedInteraction


def document():
    return json.loads(coverage.DEFAULT_INTERACTIONS_PATH.read_bytes())


def fixture(tmp_path, edit):
    data = document()
    edit(data["interactions"])
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(data), encoding="utf8")
    return path


def test_production_coverage_and_no_credit_from_metadata():
    data = coverage.report()
    assert data["training_credit"] is False
    assert len(data["rules"]) == sum(data["evidence"].values())
    assert len(data["queue"]) == len(set(data["queue"]))
    assert all(sum(counts.values()) == len(data["rules"]) for counts in data["totals"].values())
    for item in document()["interactions"]:
        plain = dict(item)
        plain.pop("coverage")
        full = VerifiedInteraction.from_dict(item)
        assert VerifiedInteraction.from_dict(plain) == full
        if full.is_disproved:
            assert full.id not in data["queue"]
        changed = VerifiedInteraction.from_dict(dict(plain, coverage={"systems": {
            name: {"state": "tested"} for name in coverage.SYSTEMS
        }}))
        assert changed.tier == full.tier and changed.is_verified == full.is_verified


@pytest.mark.parametrize("change", [
    {"priority": 0}, {"systems": {"web_typo": {"state": "partial"}}},
    {"systems": {"engine": {"state": "tested", "note": "no proof"}}},
    {"systems": {"engine": {"state": "tested", "note": "old", "patch": "old", "test": "external:probe"}}},
    {"systems": {"trainer": {"state": "not_applicable"}}},
    {"systems": {"trainer": {"state": "partial", "note": "probe", "test": "tests/no.py::test_x"}}},
    {"depends_on": ["nonexistent"]}, {"depends_on": ["shield_wall_slam_shatter"]},
])
def test_bad_tracking_fails_audit(tmp_path, change):
    path = fixture(tmp_path, lambda rows: rows[0]["coverage"].update(change))
    with pytest.raises(ValueError):
        coverage.report(path)


def test_dependency_and_review_do_not_promote(tmp_path):
    urgent = {r["rule_id"] for r in coverage.report()["rules"] if r["priority"] == 1}
    probe = [r for r in coverage.report()["queue"] if r in urgent][-1]  # Attempts lift a rule within its priority.

    def edit(rows):
        rows[0]["coverage"]["depends_on"] = [probe]

    path = fixture(tmp_path, edit)
    data = coverage.report(path)
    assert "shield_wall_slam_shatter" not in data["queue"]
    assert data["tasks"]["blocked"] >= 1
    review = dict(game_patch=data["game_patch"], registry_sha256=data["registry_sha256"],
                  training_credit=False, attempts=101, rules=[
        dict(rule_id=probe, attempts=100, arms={"one": 100}),
        dict(rule_id="new_probe", registry_status="unregistered", attempts=1)])
    report = coverage.report(path, review)
    assert report["queue"][0] == probe
    assert report["discovery_leads"] == [review["rules"][1]]
    assert report["evidence"] == data["evidence"]
    assert all(r["ranking_impact"] is None for r in report["rules"])
    review["registry_sha256"] = "stale"
    with pytest.raises(ValueError):
        coverage.report(path, review)


def test_claims_exclusive_across_agents_and_blocked_handoff(tmp_path):
    data = coverage.report()
    with ThreadPoolExecutor(max_workers=4) as pool:
        tickets = list(pool.map(lambda n: coverage.claim(data, tmp_path, str(n), kind="research")["ticket"], range(4)))
    assert len({t["rule_id"] for t in tickets}) == 4
    first = tickets[0]
    with pytest.raises(ValueError):
        coverage.finish(tmp_path, "wrong", first["rule_id"], "handoff", "no")
    with pytest.raises(ValueError, match="Write what you checked"):
        coverage.finish(tmp_path, first["agent"], first["rule_id"], "blocked", "needs gameplay capture")
    evidence = tmp_path / (first["rule_id"] + ".evidence.jsonl")
    evidence.write_text('{"question_id": "q-1", "source": "E3"}')
    with pytest.raises(ValueError, match="missing minutes"):
        coverage.finish(tmp_path, first["agent"], first["rule_id"], "blocked", "needs gameplay capture")
    evidence.write_text(json.dumps(dict(
        question_id="q-1", source="E2", minutes=5, result="not_found", summary="No thread mentions it", link="none",
        date="2026-12-22", claim="none", conflicting_accounts=0, reproducibility="none")))
    coverage.finish(tmp_path, first["agent"], first["rule_id"], "blocked", "needs gameplay capture")
    assert coverage.claim(data, tmp_path, "other", rule_id=first["rule_id"])["ticket"] is None
    assert coverage.claim(data, tmp_path, "other", kind="implementation")["work"]["status"] == "verified"


def test_read_only_reports_escape_and_preserve_ids(tmp_path):
    data = coverage.report()
    data["rules"][0]["next"] = "=1+2<script>"
    coverage.export(data, tmp_path)
    assert "<script>" not in (tmp_path / "coverage.html").read_text(encoding="utf8")
    with (tmp_path / "coverage.csv").open(encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    assert rows[0]["next"].startswith("'=")
    assert [r["rule_id"] for r in rows] == [r["id"] for r in document()["interactions"]]
    assert json.loads((tmp_path / "coverage.json").read_bytes())["queue"] == data["queue"]


def test_sensitivity_only_prioritizes_paired_cohorts(tmp_path):
    rid = "living_bomb_fire_pickup"

    def row(value, active):
        baseline = dict(score=value, enabled=[rid] if active else [])
        minus = dict(estimated=dict(score=0), potential=dict(score=0))
        return dict(training=dict(estimated=baseline, potential=baseline, without={rid: minus} if active else {}),
                    replay=dict(estimated=value, potential=value,
                                without={rid: dict(estimated=0, potential=0)} if active else {}))

    pair = {"A.softcore": row(2, True), "B.softcore": row(1, False)}
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(pair))
    data = coverage.report(sensitivity=path)
    assert data["queue"][0] == rid
    item = next(r for r in data["rules"] if r["rule_id"] == rid)
    assert item["ranking_impact"] == "winner" and item["status"] == "unverified_hypothesis"
    assert item["sensitivity"][0]["estimated"]["reversals"] == 1
    assert "estimated" not in item["sensitivity"][1]
    pair["A.softcore"]["training"]["without"].clear()
    path.write_text(json.dumps(pair))
    with pytest.raises(ValueError, match="ablation"):
        coverage.report(sensitivity=path)


def test_change_gate_requires_review_or_specific_explanation(monkeypatch):
    raw = document()
    monkeypatch.setattr(coverage.subprocess, "check_output",
                        lambda args, **kw: "base" if args[1] == "rev-parse" else json.dumps(raw))
    with pytest.raises(ValueError, match="Identify"):
        coverage.check_change("HEAD", [], None)
    rid = raw["interactions"][0]["id"]
    with pytest.raises(ValueError, match="coverage"):
        coverage.check_change("HEAD", [rid], None)
    assert coverage.check_change("HEAD", [rid], "Replayed identical probes")["affected"] == [rid]
    raw["interactions"][0].pop("coverage")
    assert coverage.check_change("HEAD", [rid], None)["reviewed"] == [rid]
