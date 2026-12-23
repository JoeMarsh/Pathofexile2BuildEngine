"""The guard that keeps a wrong rule from lifting, or breaking, a build a player follows."""

from __future__ import annotations

import json

import pytest

import rule_guard as rg
from poe2_engine import mechanic_primitives as mp
from poe2_engine import official_credit

RAW = json.loads(mp.DEFAULT_INTERACTIONS_PATH.read_text(encoding="utf-8"))


def _row(rid, fitness, *, status="accepted", source="a/map_elites_endgame.json", **stats):
    entry = {"fitness": fitness, "pinnacle_kill_rate": 1.0, "map_survival_rate": 1.0, "mana_uptime": 1.0, **stats}
    return dict(id=rid, key=f"Titan::{rid}", source=source, status=status, entry=entry, seed=1, boss_runs=10, map_runs=10)


def test_a_large_move_and_a_new_leader_are_flagged_and_small_ones_are_not():
    on = [_row("a", 60), _row("b", 58), _row("c", 40)]
    off = [_row("a", 53), _row("b", 57), _row("c", 39)]
    found = rg.compare(on, off)
    assert [(f["build"], f["why"]) for f in found["flags"]] == [
        ("Titan::a", ["moves +7.0 points", "leads its list only with the rules"])]
    assert found["changed"] == 3 and found["largest_move"] == 7.0


def test_a_build_that_falls_apart_is_flagged_although_its_score_barely_moves():
    on, off = [_row("a", 50)], [_row("a", 48, mana_uptime=0.4)]
    assert rg.compare(on, off)["flags"] == []
    flag, = rg.compare(on, off, playable=True)["flags"]
    assert flag["unplayable"] and "mana_uptime 1.00 -> 0.40" in flag["why"][0]


def test_a_weaker_build_that_still_works_passes():
    on = [_row("a", 50)]
    off = [_row("a", 46, pinnacle_kill_rate=0.7, map_survival_rate=0.85, mana_uptime=0.9)]
    assert rg.compare(on, off, playable=True)["flags"] == []


def test_a_weakness_the_build_already_had_is_not_blamed_on_the_rules():
    on, off = [_row("a", 20, map_survival_rate=0.3)], [_row("a", 19, map_survival_rate=0.27)]
    assert rg.compare(on, off, playable=True)["flags"] == []


def test_a_build_refused_without_the_rules_does_not_work():
    on, off = [_row("a", 4)], [_row("a", 4, status="rejected")]
    assert "not a valid build" in rg.compare(on, off, playable=True)["flags"][0]["why"][0]


@pytest.mark.parametrize("off", [[], [dict(_row("a", 50), seed=2)], [dict(_row("a", 50), map_runs=20)]])
def test_unmatched_results_are_refused(off):
    with pytest.raises(ValueError):
        rg.compare([_row("a", 50)], off)


def test_pick_takes_the_top_of_every_list_and_the_named_builds():
    rows = [_row(f"n{i}", i) for i in range(6)] + [_row("other", 1, source="b\\map_elites_hc.json")]
    for row in rows:
        del row["status"]
    assert {r["id"] for r in rg.pick(rows, ["Titan::n0"], top=2)} == {"n5", "n4", "n0", "other"}
    with pytest.raises(ValueError):
        rg.pick(rows, ["Titan::nothing"])


def test_pick_refuses_results_because_they_hold_no_saved_xml():
    with pytest.raises(ValueError, match="entries.jsonl"):
        rg.pick([_row("a", 1)])


def test_a_frozen_copy_holds_the_working_files_and_the_given_registry(tmp_path):
    cache, off = tmp_path / "cache", tmp_path / "off.json"
    cache.mkdir()
    (cache / "tree.json").write_text("{}", encoding="utf-8")
    (cache / "map_elites_endgame.json").write_text("{}", encoding="utf-8")
    off.write_text('{"interactions": []}', encoding="utf-8")
    dest = tmp_path / "engine"
    assert rg.freeze(dest, registry=off, cache=cache) > 50
    for name in ("scripts/reprice_archives.py", "lua/engine_bridge.lua", "src/poe2_engine/sim.py"):
        assert (dest / name).read_bytes() == (rg.ROOT / name).read_bytes()
    assert (dest / "src/poe2_engine/verified_interactions.json").read_bytes() == off.read_bytes()
    assert [p.name for p in (dest / "data/cache").iterdir()] == ["tree.json"]
    with pytest.raises(FileExistsError):
        rg.freeze(dest, cache=cache)


def test_switching_off_takes_the_credit_of_that_rule_alone(tmp_path, monkeypatch):
    rule, other = "greentusk_pair_refill", "toxic_growth_outside_poison"
    assert official_credit.allowed(rule, "refill")
    raw, done = rg.switch_off(RAW, [rule])
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(mp, "_DEFAULT_REGISTRY_CACHE", mp.load_verified_interactions(path))
    assert done == [rule] and not official_credit.allowed(rule, "refill")
    assert official_credit.allowed(other, "growth")
    with pytest.raises(ValueError):
        rg.switch_off(RAW, ["blink_roll_availability"])


def test_every_good_rule_goes_off_together():
    raw = json.loads(json.dumps(RAW))
    named = ["greentusk_pair_refill", "toxic_growth_outside_poison"]
    for row in raw["interactions"]:
        if row["status"] == "verified":
            row["validation"] = {"level": "good" if row["id"] in named else "strong"}
    assert sorted(rg.switch_off(raw, level="good")[1]) == sorted(named)


def test_a_blocked_rule_without_parts_earns_nothing(tmp_path, monkeypatch):
    """A verified rule whose own evidence is incomplete loads with a blocker and may not pay."""
    rid = "shield_wall_slam_shatter"
    raw = json.loads(json.dumps(RAW))
    rule = next(r for r in raw["interactions"] if r["id"] == rid)
    del rule["parts"]
    path = tmp_path / "registry.json"
    for patch, pays in ((rule["evidence"]["patch"], True), ("poe2_0.1", False)):
        rule["evidence"]["patch"] = patch
        path.write_text(json.dumps(raw), encoding="utf-8")
        monkeypatch.setattr(mp, "_DEFAULT_REGISTRY_CACHE", mp.load_verified_interactions(path))
        assert official_credit.allowed(rid, "any") is pays
