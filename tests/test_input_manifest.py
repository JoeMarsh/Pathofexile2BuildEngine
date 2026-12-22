"""D1: changed inputs invalidate current results. Pinned historical replays stay usable and labelled."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from poe2_engine import input_manifest as im
from poe2_engine import mechanic_primitives as mp

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "src" / "poe2_engine" / "verified_interactions.json"
DB = mp.default_game_sqlite_path()
PREVIEW = Path(os.environ.get("POE2_POB_ROOT") or ROOT / "vendor" / "PathOfBuilding-PoE2")
needs_inputs = pytest.mark.skipif(DB is None or not PREVIEW.is_dir(), reason="local game index or Preview unavailable")


def _capture(**kw):
    args = dict(mode="analysis", historical_reason="test fixture", engine_root=ROOT, registry_path=REGISTRY,
                preview_root=PREVIEW, game_index_db=DB, catalogue_dir=ROOT / "data" / "cache",
                workload={"boss_runs": 24, "map_runs": 24}, seeds=[1701], cohort={"campaign": "fixture", "lane": "official"},
                captured_at=0)
    args.update(kw)
    return im.capture(**args)


@pytest.fixture(scope="module")
def pinned():
    return _capture()


def production(m):
    """A manifest as a validated production capture would have produced it."""
    out = copy.deepcopy(m)
    out.update(mode="production", historical=False)
    out["client"]["validation"] = {"mode": "steam_current"}
    return out


# --- capture ----------------------------------------------------------------------------------


@needs_inputs
def test_manifest_records_every_required_identity(pinned):
    assert pinned["mode"] == "analysis" and pinned["historical"] is True
    assert len(pinned["engine"]["package"]["sha256"]) == 64 and pinned["engine"]["commit"]
    assert pinned["registry"]["game_patch"] and len(pinned["registry"]["rules"]) >= 58
    assert "interval_bolts" in pinned["registry"]["rules"]["orb_of_storms_cast_trigger"]["parts"]
    assert pinned["preview"]["commit"] and pinned["preview"]["calculator"]["files"] > 50
    client = pinned["client"]
    assert client["steam_build"] and client["schema_sha256"] and client["reader_sha256"] and client["index_sha256"]
    assert client["validation"] == {"mode": "historical", "reason": "test fixture"}
    assert pinned["primitives"]["skills"] > 1000 and pinned["primitives"]["requested_level"] == 20
    assert set(pinned["catalogues"]) >= {"gems.json", "tree.json", "bases.json", "uniques.json"}
    assert pinned["simulator"]["version"] and pinned["seeds"] == [1701] and pinned["cache_format"]["manifest"] == 1
    assert pinned["workload"] == {"boss_runs": 24, "map_runs": 24} and pinned["cohort"]["lane"] == "official"


@needs_inputs
def test_capture_is_deterministic_for_unchanged_inputs(pinned):
    again = _capture(captured_at=999)
    assert again["id"] == pinned["id"] and im.compare(pinned, again) == []


@needs_inputs
def test_production_needs_steam_validation_and_analysis_needs_a_reason():
    with pytest.raises(im.StaleInputsError, match="validated against the installed client"):
        _capture(mode="production", historical_reason="")
    with pytest.raises(im.StaleInputsError):
        _capture(mode="production", historical_reason="pinned")  # a reason does not make it current
    with pytest.raises(im.ManifestError):
        _capture(mode="analysis", historical_reason="")
    with pytest.raises(im.ManifestError):
        _capture(mode="guess")


@needs_inputs
def test_index_from_another_client_is_reported_as_a_mismatch(tmp_path, monkeypatch):
    from poe2_engine import game_index

    monkeypatch.setattr(game_index, "client_stamp", lambda steam: {"steam_build": "1", "index_bytes": 1, "index_mtime_ns": 1})
    ident = im.client_identity(DB, steam=tmp_path)
    assert ident["validation"]["mode"] == "steam_mismatch"
    with pytest.raises(im.StaleInputsError, match="steam_mismatch"):
        _capture(mode="production", steam=tmp_path, historical_reason="")


# --- invalidation -----------------------------------------------------------------------------


@needs_inputs
def test_unchanged_production_inputs_are_current(pinned):
    a = production(pinned)
    assert im.require_current(a, copy.deepcopy(a)) == {"usable": True, "historical": False, "label": "current", "changes": []}


@needs_inputs
def test_analysis_manifest_can_never_stand_in_for_current(pinned):
    with pytest.raises(im.StaleInputsError, match="not a current production manifest"):
        im.require_current(pinned, production(pinned))
    with pytest.raises(im.StaleInputsError, match="not captured as a validated production manifest"):
        im.require_current(production(pinned), pinned)


@needs_inputs
def test_edited_registry_invalidates_and_names_rule_and_part(pinned, tmp_path):
    raw = json.loads(REGISTRY.read_text(encoding="utf-8"))
    rule = next(r for r in raw["interactions"] if r["id"] == "orb_of_storms_cast_trigger")
    rule["parts"]["cast_trigger_frequency"]["state"] = "supported"
    edited = tmp_path / "registry.json"
    edited.write_text(json.dumps(raw), encoding="utf-8")
    live = production(pinned)
    live["registry"] = im.registry_identity(edited)
    change, = im.compare(production(pinned), live)
    assert change["component"] == "registry" and change["rules"] == ["orb_of_storms_cast_trigger"]
    assert change["parts"] == {"orb_of_storms_cast_trigger": ["cast_trigger_frequency"]}
    assert "mechanics_credit" in change["invalidates"]
    with pytest.raises(im.StaleInputsError, match="registry changed"):
        im.require_current(production(pinned), live)
    assert im.affected_rules([change], REGISTRY) == ["orb_of_storms_cast_trigger"]


@needs_inputs
def test_status_change_is_reported_and_coverage_notes_alone_are_not(pinned, tmp_path):
    raw = json.loads(REGISTRY.read_text(encoding="utf-8"))
    raw["interactions"][0]["coverage"]["next"] = "a different note"
    notes = tmp_path / "notes.json"
    notes.write_text(json.dumps(raw), encoding="utf-8")
    live = production(pinned)
    live["registry"] = im.registry_identity(notes)
    assert im.compare(production(pinned), live) == []
    hyp = next(r for r in raw["interactions"] if r["status"] == "unverified_hypothesis")
    hyp["status"] = "verified"
    promoted = tmp_path / "promoted.json"
    promoted.write_text(json.dumps(raw), encoding="utf-8")
    live["registry"] = im.registry_identity(promoted)
    change, = im.compare(production(pinned), live)
    assert change["status_changes"] == {hyp["id"]: ["unverified_hypothesis", "verified"]}


@needs_inputs
@pytest.mark.parametrize("mutate,component,scope", [
    (lambda m: m["preview"].update(commit="0" * 40), "preview", "calculator_outputs"),
    (lambda m: m["preview"]["calculator"].update(sha256="f" * 64), "preview", "import_checks"),
    (lambda m: m["client"].update(steam_build="99999999"), "client", "eligibility"),
    (lambda m: m["client"].update(reader_sha256="e" * 64), "client", "primitive_catalogue"),
    (lambda m: m["engine"]["package"].update(sha256="d" * 64), "engine", "all_results"),
    (lambda m: m["catalogues"].update({"gems.json": "c" * 64}), "catalogues", "legality"),
    (lambda m: m["simulator"].update(version="v0"), "simulator", "qualification"),
    (lambda m: m["workload"].update(map_runs=6), "workload", "simulation_outcomes"),
    (lambda m: m.update(seeds=[1]), "seeds", "simulation_outcomes"),
    (lambda m: m["cohort"].update(lane="experimental"), "cohort", "pooled_comparisons"),
    (lambda m: m["cache_format"].update(game_index=2), "cache_format", "caches"),
])
def test_each_changed_input_invalidates_current_results(pinned, mutate, component, scope):
    old, live = production(pinned), production(pinned)
    mutate(live)
    change, = im.compare(old, live)
    assert change["component"] == component and scope in change["invalidates"]
    with pytest.raises(im.StaleInputsError, match=f"{component} changed"):
        im.require_current(old, live)
    replay = im.require_current(old, live, purpose="historical_replay")
    assert replay["usable"] and replay["historical"] is True and "historical" in replay["label"]
    assert replay["changes"] == [change], "a historical replay still shows what differs from today"


@needs_inputs
def test_stale_client_widens_retest_to_rules_citing_client_stats(pinned):
    live = production(pinned)
    live["client"]["steam_build"] = "1"
    rules = im.affected_rules(im.compare(production(pinned), live), REGISTRY)
    assert {"orb_of_storms_cast_trigger", "tempest_bell_strike_shockwave", "molten_forge_anvil_strike"} <= set(rules)


@needs_inputs
def test_changed_primitive_names_the_skill_and_its_rules(pinned):
    live = production(pinned)
    live["primitives"] = copy.deepcopy(live["primitives"])
    live["primitives"]["sha256"] = "b" * 64
    live["primitives"]["skill_sha"]["Tempest Bell"] = "changed"
    change, = im.compare(production(pinned), live)
    assert change["skills"] == ["Tempest Bell"]
    assert "tempest_bell_strike_shockwave" in im.affected_rules([change], REGISTRY)
    assert "orb_of_storms_cast_trigger" not in im.affected_rules([change], REGISTRY), "unaffected sentinel"


@needs_inputs
def test_mismatched_cohorts_cannot_be_pooled(pinned):
    other = copy.deepcopy(pinned)
    assert im.same_cohort(pinned, other) == []
    other["cohort"]["campaign"] = "newer-prefix"
    other["registry"]["sha256"] = "a" * 64
    assert im.same_cohort(pinned, other) == ["registry", "cohort"]


def test_changed_build_bytes_and_logs_are_detected(tmp_path):
    build, log = tmp_path / "build.xml", tmp_path / "attempts.jsonl"
    build.write_bytes(b"<PathOfBuilding2/>")
    log.write_text("{}\n", encoding="utf-8")
    a = {"builds": im.files_identity([build]), "source_logs": im.files_identity([log])}
    build.write_bytes(b"<PathOfBuilding2 />")
    b = {"builds": im.files_identity([build]), "source_logs": im.files_identity([log, tmp_path / "gone.jsonl"])}
    changes = {c["component"]: c for c in im.compare(a, b)}
    assert changes["builds"]["files"] == [build.as_posix()]
    assert changes["source_logs"]["files"] == [(tmp_path / "gone.jsonl").as_posix()]
    assert b["source_logs"][(tmp_path / "gone.jsonl").as_posix()] == "missing"


def test_line_endings_do_not_change_package_identity(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "m.py").write_bytes(b"x = 1\ny = 2\n")
    (tmp_path / "b" / "m.py").write_bytes(b"x = 1\r\ny = 2\r\n")
    assert im.tree_digest(tmp_path / "a") == im.tree_digest(tmp_path / "b")
    (tmp_path / "b" / "m.py").write_bytes(b"x = 1\ny = 3\n")
    assert im.tree_digest(tmp_path / "a") != im.tree_digest(tmp_path / "b")


# --- attempts ---------------------------------------------------------------------------------


def test_identical_attempts_collapse_and_contradictions_are_refused():
    ident = ("source", "lane", "mode", "seed")
    a = dict(source="run-1", lane="official", mode="softcore", seed=7, score=51.0)
    b = dict(source="run-1", lane="official", mode="softcore", seed=8, score=40.0)
    rows, report = im.dedupe_attempts([a, dict(a), b], identity=ident)
    assert rows == [a, b]
    assert report == {"input": 3, "unique": 2, "identical_duplicates": 1, "inferred_or_incomplete": 0}
    with pytest.raises(im.ContradictoryAttempts, match="share the attempt identity"):
        im.dedupe_attempts([a, dict(a, score=99.0)], identity=ident)


def test_inferred_or_incomplete_attempts_are_reported_separately():
    ident = ("source", "lane", "seed")
    full = dict(source="s", lane="official", seed=1, score=1.0)
    rows, report = im.dedupe_attempts(
        [full, dict(source="s", seed=2, score=2.0), dict(full, seed=3, lane_inferred=True),
         dict(full, seed=4, lane=None)], identity=ident, inferred=("lane_inferred",))
    assert rows == [full] and report["inferred_or_incomplete"] == 3 and report["input"] == 4


# --- eligibility inputs -----------------------------------------------------------------------


def test_eligibility_has_no_stat_requirement_that_a_cross_set_union_could_satisfy():
    assert set(mp.EligibilityRule.__dataclass_fields__) == {
        "consumer_requires_tags", "consumer_excludes_tags", "consumer_excludes_stats", "producer_excludes_stats"}
    with pytest.raises(ValueError):
        mp.EligibilityRule.from_dict({"consumer_requires_stats": ["x"]})


def test_level_fallback_makes_stats_unknown_and_exclusion_rules_deny(monkeypatch):
    monkeypatch.setattr(mp, "_SKILL_STATS_CACHE", {
        "index": {"real strike": frozenset({"a"}), "odd skill": frozenset({"a"})},
        "sets": {"real strike": {"RealStrikePlayer:1": frozenset({"a"})}},
        "fallbacks": {"odd skill": (20, 1)},
    })
    assert mp.known_skill_stats("Real Strike") == frozenset({"a"})
    assert mp.skill_stat_sets("Real Strike") == {"RealStrikePlayer:1": frozenset({"a"})}
    assert mp.known_skill_stats("Odd Skill") is None and mp.skill_stat_sets("Odd Skill") is None
    assert mp.known_skill_stats("Never Heard Of It") is None
    rule = mp.load_verified_interactions().get("tempest_bell_strike_shockwave")
    assert mp.rule_eligibility(rule, consumer_stats=mp.known_skill_stats("Odd Skill")) == (
        False, "consumer_exclusion_stats_unavailable")
    assert mp.rule_eligibility(rule, consumer_stats=mp.known_skill_stats("Real Strike"))[0] is True


@pytest.mark.skipif(DB is None, reason="local game index unavailable")
def test_catalogue_keeps_stat_sets_apart_and_reports_fallbacks():
    cat = mp.extract_mechanic_primitives(DB)
    bell = cat.skill_stat_sets_index["Tempest Bell"]
    flagged = [k for k, v in bell.items() if "cannot_damage_bell_or_anvil" in v]
    assert len(bell) == 3 and len(flagged) == 1 and flagged[0].startswith("TempestBellPlayer:")
    assert "cannot_damage_bell_or_anvil" in cat.skill_stats_index["Tempest Bell"], "union stays conservative"
    for name in ("Tempest Bell", "Molten Forge", "Ice Strike", "Arc", "Orb of Storms"):
        assert name not in cat.skill_level_fallbacks
    assert all(req == 20 and got != 20 for req, got in cat.skill_level_fallbacks.values())
    low = mp.extract_mechanic_primitives(DB, level=1)
    assert low.requested_level == 1 and "Arc" not in low.skill_level_fallbacks
